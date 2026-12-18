"""R2-093: real PTY verification of `pdc tui /models`, `/theme`, `/clear`
and `/quit` via scripts/dogfood/tui_driver.py, including exit returncode and
terminal echo restoration after the child exits."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DRIVER = REPO / "scripts" / "dogfood" / "tui_driver.py"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="PTY driver uses POSIX pty/fcntl/termios",
)


def _driver(session: str, *args: str, timeout: float = 20.0) -> dict:
    proc = subprocess.run(
        [sys.executable, str(DRIVER), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    assert proc.returncode == 0, (
        f"driver {args[0]} failed rc={proc.returncode}: "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    return json.loads(proc.stdout)


def _rpc(session: str, action: str, **extra: str | None) -> dict:
    args = [action, "--session", session]
    for key, value in extra.items():
        args.append(f"--{key.replace('_', '-')}")
        if value is not None:
            args.append(str(value))
    return _driver(session, *args)


def _pdc_cmd(repo: Path) -> list[str]:
    return [sys.executable, "-m", "pedacito", "tui", str(repo)]


@pytest.mark.parametrize("cols", [100, 55])
def test_real_pty_models_theme_clear_quit_echo_restored(cols):
    tmp = Path(tempfile.mkdtemp(prefix="wp9307-r2-"))
    repo = tmp / "repo"
    xdg_config = tmp / "xdg_config"
    xdg_state = tmp / "xdg_state"
    repo.mkdir()
    (xdg_config / "pedacito").mkdir(parents=True)
    xdg_state.mkdir()
    (xdg_config / "pedacito" / "config.toml").write_text(
        'default_profile = "alpha"\n'
        'model = "alpha-model"\n'
        'base_url = "http://127.0.0.1:19999/v1"\n'
        "\n"
        "[profiles.alpha]\n"
        'model = "alpha-model"\n'
        'base_url = "http://127.0.0.1:19999/v1"\n',
        encoding="utf-8",
    )
    session = f"wp9307-r2-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    env = dict(os.environ)
    # The PTY starts inside an empty project. Exercise this worktree even
    # when the interpreter has no editable install (or a different one).
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO), env.get("PYTHONPATH"))))
    env["PEDACITO_CHECK_FOR_UPDATES"] = "0"
    started = False
    try:
        start = subprocess.run(
            [
                sys.executable, str(DRIVER), "start",
                "--session", session,
                "--cmd", shlex.join(_pdc_cmd(repo)),
                "--cwd", str(repo),
                "--rows", "24",
                "--cols", str(cols),
                "--xdg-config", str(xdg_config),
                "--xdg-state", str(xdg_state),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20.0,
            env=env,
        )
        assert start.returncode == 0, (
            f"start failed rc={start.returncode}: "
            f"stdout={start.stdout!r} stderr={start.stderr!r}"
        )
        assert json.loads(start.stdout).get("ok") is True
        started = True

        wait = _rpc(session, "wait", text="pdc tui (alpha) >", timeout="15")
        assert wait.get("matched") is True, wait.get("frame") or wait

        _rpc(session, "send", text="/models", enter=None)
        deadline = time.monotonic() + 5.0
        frame = ""
        while time.monotonic() < deadline:
            fr = _rpc(session, "frame")
            frame = str(fr.get("frame") or "")
            if "Active model:" in frame:
                break
            time.sleep(0.1)
        assert "Active model:" in frame, frame
        assert "alpha" in frame, frame

        _rpc(session, "send", text="/theme nord", enter=None)
        _rpc(session, "send", text="/clear", enter=None)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            fr = _rpc(session, "frame")
            if "Active model:" not in str(fr.get("frame") or ""):
                break
            time.sleep(0.1)
        else:
            pytest.fail("frame still showed previous /models output after /clear")

        if cols == 55:
            _rpc(session, "send", text="/help", enter=None)
            _rpc(session, "key", key="pgup")
            wait = _rpc(session, "wait", text="Scrolled back", timeout="5")
            assert wait.get("matched"), wait
            frame = _rpc(session, "frame")["frame"]
            pill = next(line for line in frame.splitlines() if "Scrolled back" in line)
            assert "PgUp/PgDn / End / Esc" in pill, frame
            _rpc(session, "key", key="esc")

        _rpc(session, "send", text="/quit", enter=None)
        status: dict = {}
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            status = _rpc(session, "status")
            if status.get("alive") is False:
                break
            time.sleep(0.1)
        assert status.get("alive") is False, status
        assert status.get("returncode") == 0, status
        assert status.get("echo_restored") is True, status
    finally:
        if started:
            try:
                _driver(session, "stop", "--session", session)
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
