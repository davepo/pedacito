"""WP-9508: instance management and public identity surfaces."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import instance_ui, instances, isolation


@pytest.fixture(autouse=True)
def _isolate_instance_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(tmp_path / "instances"))
    monkeypatch.delenv(instances.ENV_INSTANCE, raising=False)
    monkeypatch.setattr(instances, "_FROZEN_IDENTITY", None)


def cli(*args, code=0):
    run = subprocess.run([sys.executable, "-m", "pedacito", "instance", *args, "--json"],
                         capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == code, (run.stdout, run.stderr)
    assert "Traceback" not in run.stderr
    assert "owner_token" not in run.stdout
    return json.loads(run.stdout)


def test_management_and_refusals(monkeypatch):
    status = cli("status")
    assert status["active"]["cleanup_protected"]
    assert Path(status["active"]["browser_data_dir"]).name == "browser"
    assert Path(status["active"]["browser_data_dir"]).parent == Path(
        status["active"]["cache_dir"])
    created = cli("create", "alpha")["instance"]
    assert Path(created["browser_data_dir"]) == (
        Path(created["cache_dir"]) / "browser")
    listed, = cli("list")["instances"]
    assert listed["instance_id"] == created["instance_id"]
    assert listed["browser_data_dir"] == created["browser_data_dir"]
    assert cli("inspect", "alpha")["instance"]["browser_data_dir"] == (
        created["browser_data_dir"])
    assert not listed["owner_alive"]
    assert cli("restart", "alpha")["instance"]["generation"] == 2
    assert "--yes" in cli("cleanup", "alpha", code=2)["error"]
    ident = instances.inspect_instance("alpha").identity
    lock = ident.locks_dir / "busy"
    lock.touch()
    assert cli("inspect", "alpha")["instance"]["cleanup_protected"]
    assert "locks" in cli("cleanup", "alpha", "--yes", code=2)["error"]
    lock.unlink()
    with monkeypatch.context() as env:
        env.setenv(instances.ENV_INSTANCE, "alpha")
        assert "protected" in cli("cleanup", "alpha", "--yes", code=2)["error"]
    assert cli("cleanup", "alpha", "--yes")["removed"] == ["alpha"]
    assert not ident.root.exists()


def test_stale_temporary_requires_confirmation():
    item = cli("create", "--temporary")["instance"]
    assert item["temporary"]
    assert "--yes" in cli("restart", item["name"], code=2)["error"]
    new = cli("restart", item["name"], "--yes")["instance"]
    assert new["instance_id"] != item["instance_id"]


@pytest.mark.parametrize("kind", ["personal", "named", "temporary"])
def test_local_surfaces_use_frozen_identity(kind, monkeypatch, tmp_path):
    from pedacito.config import Config
    from pedacito.gui import server
    from pedacito.tui import TuiSession, _display_width

    if kind != "personal":
        info = instances.create_instance("alpha", temporary=kind == "temporary")
        instances.freeze_instance(info.name)
    else:
        instances.freeze_instance()
    monkeypatch.setenv(instances.ENV_INSTANCE, "missing")
    expected = "personal" if kind == "personal" else f"{kind}: alpha"
    page = server.index_html((server.STATIC / "index.html").read_bytes()).decode()
    assert f'data-instance="{expected}' in page
    assert f"<title>pedacito — {expected}" in page
    assert expected in instance_ui.window_title("Pedacito")
    assert str(tmp_path) not in page
    session = TuiSession(tmp_path, Config(check_for_updates=False), client=None,
                         headless=True, width=80, height=24)
    try:
        line = session.header_lines(80)[1]
        assert expected in line
        assert _display_width(line) <= 80
    finally:
        session.close()


@pytest.mark.parametrize("isolated,protected,expected", [
    (False, False, "isolation off"),
    (True, False, "--isolated"),
    (False, True, "--protect-config"),
    (True, True, "--isolated --protect-config"),
])
def test_runtime_modes(isolated, protected, expected, monkeypatch, capsys, tmp_path):
    from pedacito.cli.cmd_ops import _cmd_instance
    from pedacito.config import Config
    from pedacito.gui import server
    from pedacito.tui import TuiSession

    instances.freeze_instance()
    monkeypatch.setattr(isolation, "_ACTIVE_ISO", object() if isolated else None)
    monkeypatch.setattr(isolation, "_PROTECT_STATE", SimpleNamespace(active=protected))
    args = SimpleNamespace(action="status", name=None, temporary=False, json=True)
    assert _cmd_instance(args) == 0
    active = json.loads(capsys.readouterr().out)["active"]
    assert active["isolated"] is isolated
    assert active["protect_config"] is protected
    assert active["cleanup_protected"]
    args.json = False
    assert _cmd_instance(args) == 0
    assert f"Runtime: {expected}\n" in capsys.readouterr().out

    badge = f"{expected} · personal" if isolated or protected else f"personal · {expected}"
    assert instance_ui.window_title("Pedacito") == f"Pedacito — {badge}"
    page = server.index_html((server.STATIC / "index.html").read_bytes()).decode()
    assert f'data-instance="{badge}"' in page
    session = TuiSession(tmp_path, Config(check_for_updates=False), client=None,
                         headless=True, width=80, height=24)
    try:
        line = session.header_lines(80)[1]
        assert (badge if isolated or protected else "personal") in line
        assert ("--isolated" in line) is isolated
        assert ("--protect-config" in line) is protected
    finally:
        session.close()
