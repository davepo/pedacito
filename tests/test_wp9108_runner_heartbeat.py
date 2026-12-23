"""WP-9108 (Task 8E): Output-heartbeat awareness, finite wall ceilings,
expected-silent solver execution (P3), and owned process-tree cleanup (G5).

All execution tests spawn real Python subprocesses.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import proc, runner  # noqa: E402


def _read_pids(path: Path, timeout: float = 5.0) -> tuple[int, int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                parts = text.split()
                if len(parts) == 2:
                    return int(parts[0]), int(parts[1])
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    raise AssertionError(f"child never wrote pidfile: {path}")


def _pid_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    proc_stat = Path(f"/proc/{pid}/stat")
    has_proc = Path("/proc").is_dir()
    while time.monotonic() < deadline:
        if has_proc:
            try:
                state = proc_stat.read_text(encoding="utf-8").split()[2]
            except OSError:
                return True
            if state in ("Z", "X"):
                return True
        elif os.name == "nt":
            try:
                res = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                    capture_output=True, text=True, timeout=5,
                    encoding="utf-8", errors="replace",
                )
                if str(pid) not in res.stdout:
                    return True
            except OSError:
                return True
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            try:
                stat = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(pid)],
                    capture_output=True, text=True, timeout=5,
                    encoding="utf-8", errors="replace",
                ).stdout.strip()
            except OSError:
                stat = ""
            if not stat or stat.startswith("Z"):
                return True
        time.sleep(0.02)
    return False


# --- 1. Output-heartbeat with finite wall ceiling ----------------------------

def test_active_noisy_process_survives_short_idle_timeout(tmp_path):
    """An active process emitting stdout/stderr progress past idle_timeout
    must NOT be killed prematurely while inside max_wall_seconds."""
    script = tmp_path / "noisy_ok.py"
    script.write_text(
        "import sys, time\n"
        "for i in range(10):\n"
        "    stream = sys.stdout if i % 2 == 0 else sys.stderr\n"
        "    stream.write(f'step {i}\\n')\n"
        "    stream.flush()\n"
        "    time.sleep(0.10)\n"
        "print('done-ok', flush=True)\n",
        encoding="utf-8",
    )

    rc, out, stopped, secs = proc.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        idle_timeout=0.6,
        max_wall_seconds=8.0,
    )
    assert stopped == "", (rc, out, stopped, secs)
    assert rc == 0
    assert "step 0" in out
    assert "step 9" in out
    assert "done-ok" in out
    assert secs >= 0.8

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script)],
        idle_timeout=0.6,
        max_wall_seconds=8.0,
    )
    assert res["ok"] is True, res
    assert res["exit_code"] == 0
    assert res["timed_out"] is False
    assert res["cancelled"] is False
    assert res["stopped"] == ""
    assert res["elapsed_seconds"] >= 0.8
    assert "done-ok" in res["stdout"]


def test_stderr_only_heartbeat_keeps_process_alive(tmp_path):
    """Progress written solely to stderr refreshes the output heartbeat."""
    script = tmp_path / "stderr_heartbeat.py"
    script.write_text(
        "import sys, time\n"
        "for i in range(10):\n"
        "    sys.stderr.write(f'err-tick {i}\\n')\n"
        "    sys.stderr.flush()\n"
        "    time.sleep(0.10)\n"
        "sys.stderr.write('stderr-complete\\n')\n",
        encoding="utf-8",
    )

    rc, out, stopped, _secs = proc.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        idle_timeout=0.6,
        max_wall_seconds=8.0,
    )
    assert stopped == ""
    assert rc == 0
    assert "stderr-complete" in out


def test_noisy_over_budget_process_killed_at_finite_wall_limit(tmp_path):
    """A noisy process emitting continuous output past max_wall_seconds
    MUST still be killed cleanly at the finite wall limit."""
    script = tmp_path / "noisy_forever.py"
    script.write_text(
        "import time\n"
        "i = 0\n"
        "while True:\n"
        "    print(f'tick {i}', flush=True)\n"
        "    i += 1\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )

    rc, out, stopped, secs = proc.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        idle_timeout=0.3,
        max_wall_seconds=0.6,
    )
    assert stopped == "timeout", (rc, stopped, secs)
    assert secs < 3.0
    assert "tick 0" in out

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script)],
        idle_timeout=0.3,
        max_wall_seconds=0.6,
    )
    assert res["ok"] is False
    assert res["timed_out"] is True
    assert res["exit_code"] == 124
    assert res["stopped"] == "timeout"
    assert res["cancelled"] is False
    assert "wall limit" in res["stderr"]
    assert res["elapsed_seconds"] < 3.0


def test_silent_hung_process_killed_at_idle_timeout(tmp_path):
    """A truly silent hung process (expected_silent=False) must time out
    cleanly at idle_timeout well before max_wall_seconds."""
    script = tmp_path / "silent_hang.py"
    script.write_text(
        "import time\n"
        "print('booted', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    rc, out, stopped, secs = proc.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        idle_timeout=0.6,
        max_wall_seconds=8.0,
        expected_silent=False,
    )
    assert stopped == "idle", (rc, out, stopped, secs)
    assert secs < 4.0
    assert "booted" in out

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script)],
        idle_timeout=0.6,
        max_wall_seconds=8.0,
        expected_silent=False,
    )
    assert res["ok"] is False
    assert res["timed_out"] is True
    assert res["exit_code"] == 124
    assert res["stopped"] == "idle"
    assert "idle limit" in res["stderr"]
    assert "booted" in res["stdout"]
    assert res["elapsed_seconds"] < 4.0


# --- 2. Expected-silent solver execution (P3) -------------------------------

def test_expected_silent_solver_survives_idle_and_reports_elapsed_p3(tmp_path):
    """P3: With expected_silent=True, a healthy silent solver running longer
    than idle_timeout completes within max_wall_seconds and reports elapsed."""
    script = tmp_path / "silent_solver.py"
    script.write_text(
        "import time\n"
        "time.sleep(0.65)\n"
        "print('solver converged', flush=True)\n",
        encoding="utf-8",
    )

    rc, out, stopped, secs = proc.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        idle_timeout=0.2,
        max_wall_seconds=4.0,
        expected_silent=True,
    )
    assert stopped == "", (rc, out, stopped, secs)
    assert rc == 0
    assert "solver converged" in out
    assert secs >= 0.55

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script)],
        idle_timeout=0.2,
        max_wall_seconds=4.0,
        expected_silent=True,
    )
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["timed_out"] is False
    assert res["cancelled"] is False
    assert res["stopped"] == ""
    assert res["expected_silent"] is True
    assert res["elapsed_seconds"] >= 0.55
    assert res["duration_ms"] >= 550
    assert "solver converged" in res["stdout"]


def test_expected_silent_over_budget_killed_at_wall_deadline_p3(tmp_path):
    """P3: A silent solver that exceeds its bounded per-command wall deadline
    is NOT killed at idle_timeout, and IS killed at max_wall_seconds."""
    script = tmp_path / "runaway_solver.py"
    script.write_text(
        "import time\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script)],
        idle_timeout=0.15,
        max_wall_seconds=0.55,
        expected_silent=True,
    )
    assert res["ok"] is False
    assert res["timed_out"] is True
    assert res["exit_code"] == 124
    assert res["stopped"] == "timeout"
    assert res["expected_silent"] is True
    assert res["elapsed_seconds"] >= 0.45
    assert res["elapsed_seconds"] < 3.0


def test_expected_silent_cancelled_immediately_by_cancel_event_p3(tmp_path):
    """P3: Stop/cancel_event terminates an expected_silent solver promptly."""
    script = tmp_path / "cancellable_solver.py"
    script.write_text(
        "import time\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    cancel_ev = threading.Event()
    timer = threading.Timer(0.2, cancel_ev.set)
    timer.start()
    try:
        res = runner.run_project_command(
            tmp_path,
            [sys.executable, str(script)],
            idle_timeout=0.1,
            max_wall_seconds=10.0,
            expected_silent=True,
            cancel_event=cancel_ev,
        )
    finally:
        timer.cancel()

    assert res["ok"] is False
    assert res["cancelled"] is True
    assert res["timed_out"] is False
    assert res["stopped"] == "cancelled"
    assert res["exit_code"] == 130
    assert res["elapsed_seconds"] < 2.5


# --- 3. Owned process-tree termination, handle cleanup & clean rebuild (G5) -

TREE_BUILDER_SCRIPT = r"""
import os
import subprocess
import sys
import time
from pathlib import Path

pidfile = Path(sys.argv[1])
build_dir = Path(sys.argv[2])
build_dir.mkdir(parents=True, exist_ok=True)
(build_dir / "partial.obj").write_text("building\n", encoding="utf-8")

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"]
)
# Emit the start marker before publishing the PID file the stopper waits
# for, so cancelling on a loaded runner can never race ahead of the output
# assertion below.
print("build-started", flush=True)
pidfile.write_text(f"{os.getpid()} {child.pid}\n", encoding="utf-8")
time.sleep(60)
"""


def test_cancel_kills_owned_process_tree_and_permits_clean_rebuild_g5(tmp_path):
    """G5: Stopping a running build terminates parent + spawned child PIDs,
    releases pipe handles, and permits an immediate clean rebuild."""
    script = tmp_path / "build_tree.py"
    script.write_text(TREE_BUILDER_SCRIPT, encoding="utf-8")
    pidfile = tmp_path / "pids.txt"
    build_dir = tmp_path / "build"

    cancel_ev = threading.Event()

    def stop_once_started():
        _read_pids(pidfile, timeout=5.0)
        cancel_ev.set()

    stopper = threading.Thread(target=stop_once_started, daemon=True)
    stopper.start()

    res = runner.run_project_command(
        tmp_path,
        [sys.executable, str(script), str(pidfile), str(build_dir)],
        idle_timeout=0.0,
        max_wall_seconds=15.0,
        cancel_event=cancel_ev,
    )
    stopper.join(timeout=5.0)

    assert res["ok"] is False
    assert res["cancelled"] is True
    assert res["stopped"] == "cancelled"
    assert "build-started" in res["stdout"]

    parent_pid, child_pid = _read_pids(pidfile)
    assert _pid_dead(parent_pid), f"parent {parent_pid} survived cancel"
    assert _pid_dead(child_pid), f"child {child_pid} survived cancel"

    # Immediate clean rebuild: delete stale partial build output and rebuild.
    shutil.rmtree(build_dir)
    rebuild_script = tmp_path / "rebuild_ok.py"
    rebuild_script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "out = Path(sys.argv[1])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'artifact.bin').write_text('clean-ok\\n', encoding='utf-8')\n"
        "print('rebuild-complete', flush=True)\n",
        encoding="utf-8",
    )
    rebuild = runner.run_project_command(
        tmp_path,
        [sys.executable, str(rebuild_script), str(build_dir)],
        max_wall_seconds=5.0,
    )
    assert rebuild["ok"] is True
    assert rebuild["exit_code"] == 0
    assert "rebuild-complete" in rebuild["stdout"]
    assert (build_dir / "artifact.bin").read_text(encoding="utf-8") == "clean-ok\n"


def test_timeout_kills_owned_process_tree_and_releases_fds_g5(tmp_path):
    """G5: Wall timeout kills parent + spawned child and does not leak FDs."""
    script = tmp_path / "timeout_tree.py"
    script.write_text(TREE_BUILDER_SCRIPT, encoding="utf-8")

    fd_dir = Path("/proc/self/fd")
    fds_before = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else None

    for idx in range(3):
        pidfile = tmp_path / f"pids_{idx}.txt"
        build_dir = tmp_path / f"build_{idx}"
        rc, _out, stopped, secs = proc.run(
            [sys.executable, str(script), str(pidfile), str(build_dir)],
            cwd=tmp_path,
            max_wall_seconds=0.45,
        )
        assert stopped == "timeout", (idx, rc, stopped, secs)
        parent_pid, child_pid = _read_pids(pidfile)
        assert _pid_dead(parent_pid), f"parent {parent_pid} survived timeout"
        assert _pid_dead(child_pid), f"child {child_pid} survived timeout"

    if fds_before is not None:
        fds_after = len(list(fd_dir.iterdir()))
        assert fds_after <= fds_before, (fds_before, fds_after)


# --- 4. Limit resolution & edge cases ---------------------------------------

def test_limit_resolution_and_validation(tmp_path):
    # Stricter ceiling wins when both timeout and max_wall_seconds are given.
    assert proc._resolve_limits(10.0, 0.5, 0.1, False) == (0.5, 0.1)
    assert proc._resolve_limits(0.5, 10.0, 0.1, False) == (0.5, 0.1)
    # expected_silent suppresses idle_timeout and guarantees a bounded wall limit.
    assert proc._resolve_limits(None, None, 0.2, True) == (
        proc.DEFAULT_SILENT_WALL_SECONDS, 0.0)
    assert proc._resolve_limits(None, 30.0, 0.2, True) == (30.0, 0.0)

    # runner respects max_wall_seconds larger than DEFAULT_TIMEOUT when timeout=None.
    assert runner._resolve_wall_seconds(None, 1200.0) == 1200.0
    assert runner._resolve_wall_seconds(None, None) == float(runner.DEFAULT_TIMEOUT)
    assert runner._resolve_wall_seconds(5.0, 2.0) == 2.0

    with pytest.raises(ValueError):
        proc.run([sys.executable, "-c", "print(1)"], cwd=tmp_path, max_wall_seconds=0)
    with pytest.raises(ValueError):
        runner.run_project_command(
            tmp_path, [sys.executable, "-c", "print(1)"], max_wall_seconds=-1)

    pre_cancelled = threading.Event()
    pre_cancelled.set()
    res = runner.run_project_command(
        tmp_path,
        [sys.executable, "-c", "print('should-not-run')"],
        cancel_event=pre_cancelled,
    )
    assert res["ok"] is False
    assert res["cancelled"] is True
    assert res["stopped"] == "cancelled"
    assert res["stdout"] == ""
