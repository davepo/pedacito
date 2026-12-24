"""WP-9620: portability stress regressions.

Derived from a470de5, cd36c12, 29a7b90 and 5eb40df:
* Windows path/fixture logic with controlled inputs (no global platform
  spoofing) and 10/10 concurrent project-memory writers under transient and
  persistent replacement failures;
* real subprocess output heartbeat: stdout-only, stderr-only, silence, and
  Python startup before the silent idle window;
* PTY slave backpressure requiring EAGAIN on Linux/macOS with an unread
  master, plus lockstep file rewind;
* bounded waits with timeout diagnostics and teardown joins, checking for
  leaked threads/ports/environment changes.
"""
from __future__ import annotations

import errno
import os
import sys
import threading
from pathlib import Path, PureWindowsPath

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from pedacito import checkpoints, fileio, memory, proc, session_store  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from tests.helpers import wp9501_fixtures as wp  # noqa: E402
from tests.helpers import wp9620_stress as stress  # noqa: E402


# ---------------------------------------------------------------------------
# Windows path / fixture logic with controlled inputs
# ---------------------------------------------------------------------------

def test_windows_path_and_appdata_fixture_logic_controlled_inputs(tmp_path):
    windows_cfg = PureWindowsPath(
        r"C:\Users\ci\AppData\Roaming\pedacito\config.toml")
    posix_spelling = windows_cfg.as_posix()
    assert posix_spelling == "C:/Users/ci/AppData/Roaming/pedacito/config.toml"
    report = f"saved configuration to {posix_spelling}"
    recovery = f"`pdc setup --config {posix_spelling}`"
    assert posix_spelling in report
    assert posix_spelling in recovery
    # Raw str(PureWindowsPath) uses backslashes; it must not be asserted
    # against the POSIX-serialized report (the a470de5 regression).
    raw_windows = str(windows_cfg)
    assert "\\" in raw_windows
    assert raw_windows not in report

    env = stress.fresh_env(tmp_path / "iso")
    for key in ("APPDATA", "LOCALAPPDATA"):
        path = Path(env[key])
        assert path.is_dir()
        assert path.name in ("appdata", "localappdata")
    # The Windows fixture creates APPDATA/LOCALAPPDATA; a "nothing persisted"
    # assertion must snapshot before/after instead of assuming an empty root.
    root = Path(env["APPDATA"])
    before = set(root.rglob("*"))
    (root / "pedacito").mkdir()
    after = set(root.rglob("*"))
    assert after != before
    assert after - before == {root / "pedacito"}


# ---------------------------------------------------------------------------
# Deadlines: real subprocess heartbeat / startup / silence
# ---------------------------------------------------------------------------

def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_heartbeat_stdout_only_and_stderr_only_survive_without_thread_leak(tmp_path):
    env_root = tmp_path / "env"
    env = stress.fresh_env(env_root)
    stdout_script = _script(
        tmp_path, "stdout_ticks.py",
        "import sys, time\n"
        "for i in range(5):\n"
        "    print(f'out-tick {i}', flush=True)\n"
        "    time.sleep(0.12)\n"
        "print('stdout-complete', flush=True)\n")
    stderr_script = _script(
        tmp_path, "stderr_ticks.py",
        "import sys, time\n"
        "for i in range(5):\n"
        "    sys.stderr.write(f'err-tick {i}\\n')\n"
        "    sys.stderr.flush()\n"
        "    time.sleep(0.12)\n"
        "sys.stderr.write('stderr-complete\\n')\n"
        "sys.stderr.flush()\n")
    with stress.stable_process_state("heartbeat"):
        rc, out, stopped, secs = proc.run(
            [sys.executable, str(stdout_script)], cwd=tmp_path, env=env,
            idle_timeout=0.9, max_wall_seconds=10.0)
        assert stopped == "", (rc, out, stopped, secs)
        assert rc == 0 and "out-tick 4" in out and "stdout-complete" in out
        assert secs >= 0.35

        rc2, out2, stopped2, secs2 = proc.run(
            [sys.executable, str(stderr_script)], cwd=tmp_path, env=env,
            idle_timeout=0.9, max_wall_seconds=10.0)
        assert stopped2 == "", (rc2, out2, stopped2, secs2)
        assert rc2 == 0 and "err-tick 4" in out2 and "stderr-complete" in out2
        assert secs2 >= 0.35


def test_real_silence_times_out_and_startup_is_bounded(tmp_path):
    env = stress.fresh_env(tmp_path / "env")
    silent = _script(
        tmp_path, "silent.py",
        "import time\n"
        "print('booted', flush=True)\n"
        "time.sleep(60)\n")
    # Real silence after startup is killed at the idle limit.
    with stress.stable_process_state("silence"):
        rc, out, stopped, secs = proc.run(
            [sys.executable, str(silent)], cwd=tmp_path, env=env,
            idle_timeout=0.8, max_wall_seconds=8.0, expected_silent=False)
        assert stopped == "idle", (rc, out, stopped, secs)
        assert "booted" in out
        assert secs < 5.0, f"silence wait not bounded: {secs:.2f}s"

    # Python startup delay is part of bounded observation; after boot the
    # silent window still times out and no reader thread leaks.
    delayed = _script(
        tmp_path, "startup_delay.py",
        "import time\n"
        "time.sleep(0.20)\n"
        "print('booted-after-startup', flush=True)\n"
        "time.sleep(60)\n")
    rc2, out2, stopped2, secs2 = proc.run(
        [sys.executable, str(delayed)], cwd=tmp_path, env=env,
        idle_timeout=0.8, max_wall_seconds=8.0, expected_silent=False)
    assert stopped2 == "idle", (rc2, out2, stopped2, secs2)
    assert "booted-after-startup" in out2
    assert 0.2 < secs2 < 5.0

    # expected_silent still gets a finite wall deadline (not idle-killed).
    rc3, out3, stopped3, secs3 = proc.run(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path, env=env, idle_timeout=0.15, max_wall_seconds=0.55,
        expected_silent=True)
    assert stopped3 == "timeout", (rc3, out3, stopped3, secs3)
    assert secs3 < 4.0


# ---------------------------------------------------------------------------
# PTY semantics: child stdout backpressure (slave write + unread master)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform == "win32" or wp.pty is None,
                    reason="POSIX PTY semantics")
def test_pty_slave_backpressure_requires_eagain_with_unread_master():
    with stress.stable_process_state("pty-backpressure"):
        with pytest.raises(OSError) as excinfo:
            wp.bad_pty_backpressure(payload_mb=2)
        assert isinstance(excinfo.value, BlockingIOError)
        assert excinfo.value.errno == errno.EAGAIN, excinfo.value
        assert "PTY backpressure" in str(excinfo.value)
        # The draining fixed control still completes without blocking.
        assert wp.fixed_pty_backpressure(payload_mb=1) is True


def test_rewind_restores_files_and_releases_workers(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "beta.py").write_text("BETA = 1\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(proj, "baseline", mode="task")
    store = session_store.SessionStore(proj)
    try:
        rec = store.create_session(title="rewind", mode="task")
        store.append_turn(rec.session_id, "user", "change beta")
        turn = store.append_turn(
            rec.session_id, "assistant", "changed beta", checkpoint_id=cp["id"])
        (proj / "beta.py").write_text("BETA = 9\n", encoding="utf-8")
        with stress.no_leaked_threads("rewind"):
            result = store.rewind(
                rec.session_id, turn.turn_id, restore_files=True)
            assert result.ok, result
            assert result.files_restored >= 1
            assert (proj / "beta.py").read_text(encoding="utf-8") == "BETA = 1\n"
            assert store.get_session(rec.session_id).head_turn_id == turn.turn_id
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Windows concurrency: 10/10 project-memory writers, transient/permanent errors
# ---------------------------------------------------------------------------

def _memory_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    env_root = tmp_path / "env"
    env = stress.fresh_env(env_root)
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, env[key])
    monkeypatch.setattr(
        config_mod, "USER_CONFIG",
        Path(env["XDG_CONFIG_HOME"]) / "pedacito" / "config.toml")
    return root


def test_ten_concurrent_remember_calls_keep_both_stores_consistent(
        tmp_path, monkeypatch):
    root = _memory_root(tmp_path, monkeypatch)
    barrier = threading.Barrier(10)
    outcomes: list[tuple[bool, str]] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            ok, msg = memory.remember(root, f"fact: concurrent fact {i}")
            with lock:
                outcomes.append((ok, msg))
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(i,), name=f"remember-{i}")
        for i in range(10)
    ]
    try:
        with stress.stable_process_state("concurrent-remember"):
            for thread in threads:
                thread.start()
            stress.bounded_wait(
                lambda: all(not t.is_alive() for t in threads),
                timeout=20.0, label="concurrent remember threads",
                diagnostics=lambda: repr(outcomes))
    finally:
        for thread in threads:
            thread.join(timeout=5.0)
            assert not thread.is_alive(), f"thread {thread.name} leaked"
    assert not errors, errors
    assert len(outcomes) == 10
    assert all(ok for ok, _ in outcomes), outcomes
    texts = [entry[2] for entry in memory.entries(root)
             if "concurrent fact" in entry[2]]
    assert len(texts) == 10
    records = [r for r in memory.inspect_records(root)
               if "concurrent fact" in r["text"]]
    assert len(records) == 10


def test_transient_replacement_failure_retries_and_persistent_fails_closed(
        tmp_path, monkeypatch):
    root = _memory_root(tmp_path, monkeypatch)
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            exc = PermissionError(5, "Access is denied", str(dst))
            exc.winerror = 5  # type: ignore[attr-defined]
            raise exc
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(fileio, "_OS_REPLACE_DELAYS", (0.0, 0.0, 0.0))
        mp.setattr(os, "replace", flaky_replace)
        ok, msg = memory.remember(root, "fact: transient replace survives")
    assert ok, msg
    assert calls["n"] >= 3
    assert any("transient replace survives" in e[2]
               for e in memory.entries(root))
    assert any("transient replace survives" in r["text"]
               for r in memory.inspect_records(root))

    # Permanent sharing denial fails closed: old bytes survive in both stores
    # and the failed call raises instead of reporting success.
    memory_file = root / ".pedacito" / "memory.md"
    records_file = root / ".pedacito" / memory.RECORDS_FILE
    before_memory = memory_file.read_bytes()
    before_records = records_file.read_bytes()

    def failing_replace(src, dst):
        exc = PermissionError(32, "The process cannot access the file", str(dst))
        exc.winerror = 32  # type: ignore[attr-defined]
        raise exc

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", failing_replace)
        with pytest.raises(PermissionError):
            memory.remember(root, "fact: must never land")
    assert memory_file.read_bytes() == before_memory
    assert records_file.read_bytes() == before_records
    assert not any("must never land" in e[2] for e in memory.entries(root))


def test_memory_validation_retries_transient_windows_resolve_error(
        tmp_path, monkeypatch):
    root = _memory_root(tmp_path, monkeypatch)
    real_resolve = Path.resolve
    attempts = {"n": 0}

    def flaky_resolve(self, *args, **kwargs):
        if self.name == "memory.md" and attempts["n"] < 2:
            attempts["n"] += 1
            exc = PermissionError(5, "Access is denied", str(self))
            exc.winerror = 5  # type: ignore[attr-defined]
            raise exc
        return real_resolve(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(fileio, "_OS_REPLACE_DELAYS", (0.0, 0.0, 0.0))
        mp.setattr(Path, "resolve", flaky_resolve)
        ok, msg = memory.remember(root, "fact: validation retry survives")
    assert ok, msg
    assert attempts["n"] == 2
    assert any("validation retry survives" in e[2]
               for e in memory.entries(root))


def test_unsafe_project_memory_path_fails_closed(tmp_path, monkeypatch):
    root = _memory_root(tmp_path, monkeypatch)
    outside = tmp_path / "outside.md"
    outside.write_text("DO NOT TOUCH\n", encoding="utf-8")
    ped_dir = root / ".pedacito"
    ped_dir.mkdir(parents=True)
    link = ped_dir / "memory.md"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    ok, msg = memory.remember(root, "fact: escape attempt")
    assert not ok and "unsafe project memory path" in msg
    assert outside.read_text(encoding="utf-8") == "DO NOT TOUCH\n"

    link.unlink()
    link.write_text("# memory\n", encoding="utf-8")
    records_link = ped_dir / memory.RECORDS_FILE
    records_link.symlink_to(tmp_path / "outside-records.json")
    ok2, msg2 = memory.remember(root, "fact: record escape attempt")
    assert not ok2 and "unsafe project memory path" in msg2
    assert not (tmp_path / "outside-records.json").exists()
    assert "record escape attempt" not in link.read_text(encoding="utf-8")
