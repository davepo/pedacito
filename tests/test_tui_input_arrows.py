"""Regression tests for ordinary horizontal-arrow prompt editing."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import textwrap
import threading
import time

import pytest

try:
    import fcntl
    import pty
    import termios
except ImportError:  # Windows has no POSIX PTY/termios.
    fcntl = None  # type: ignore[assignment]
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pedacito.config import Config
from pedacito.tui import TuiSession, parse_escape_sequence


def _config() -> Config:
    cfg = Config()
    cfg.check_for_updates = False
    cfg.show_update_reminder = False
    return cfg


def test_ordinary_horizontal_arrows_decode_before_generic_csi():
    assert parse_escape_sequence("\x1b[D") == ("LEFT", 3)
    assert parse_escape_sequence("\x1b[C") == ("RIGHT", 3)
    assert parse_escape_sequence("\x1b[Dx") == ("LEFT", 3)
    assert parse_escape_sequence("\x1b[Cx") == ("RIGHT", 3)
    assert parse_escape_sequence("\x1b[1;2D") == ("SHIFT_LEFT", 6)
    assert parse_escape_sequence("\x1b[1;2C") == ("SHIFT_RIGHT", 6)


def test_horizontal_arrows_insert_mid_string_and_preserve_surrounding_text(
        tmp_path):
    session = TuiSession(tmp_path, _config(), headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO(),
                         width=80, height=24)
    try:
        session.feed_keys("ac")
        session.feed_keys(["\x1b[D", "b"])
        assert session.input_buf == "abc"
        assert session.cursor_pos == 2

        session.feed_keys(["\x1b[C", "d"])
        assert session.input_buf == "abcd"
        assert session.cursor_pos == 4
    finally:
        session.close()


_CHILD_PROGRAM = textwrap.dedent(
    """
    import json
    import os
    import sys

    from pedacito.config import Config
    from pedacito.tui import TuiSession

    cfg = Config()
    cfg.check_for_updates = False
    cfg.show_update_reminder = False
    session = TuiSession(sys.argv[1], cfg, headless=False, color=False)
    report_fd = int(sys.argv[2])

    def emit(event, **fields):
        payload = {
            "event": event,
            "buf": session.input_buf,
            "cursor": session.cursor_pos,
        }
        payload.update(fields)
        os.write(report_fd, (json.dumps(payload) + "\\n").encode("utf-8"))

    original_handle_key = session.handle_key
    def handle_key(key, *, col=None, row=None):
        result = original_handle_key(key, col=col, row=row)
        emit("key", key=key, handled=result)
        return result
    session.handle_key = handle_key

    original_handle_ctrl_c = session._handle_ctrl_c
    def handle_ctrl_c():
        original_handle_ctrl_c()
        emit("ctrl_c")
    session._handle_ctrl_c = handle_ctrl_c

    def handle_line(line):
        emit("submit", line=line)
        session._quit = True
        return False
    session.handle_line = handle_line

    original_redraw = session._redraw
    last_size = [None]
    def redraw(force=False):
        original_redraw(force)
        size = getattr(session, "_last_rendered_size", None)
        if size is not None and size != last_size[0]:
            last_size[0] = size
            emit("redraw", rendered_size=size)
    session._redraw = redraw

    session.run()
    """
)


@pytest.mark.skipif(pty is None or not hasattr(signal, "SIGWINCH"),
                    reason="real PTY and SIGWINCH require POSIX")
def test_real_pty_arrow_editing_controls_and_resize_continuity(tmp_path):
    """Drive the interactive loop through a PTY, including a live ioctl resize.

    COLUMNS/LINES are removed from the child environment: the asserted sizes
    must come from the PTY itself via the existing _screen_size/SIGWINCH path.
    """
    master, slave = pty.openpty()
    report_r, report_w = os.pipe()
    proc = None
    output = bytearray()
    fds = [master, slave, report_r, report_w]
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 90, 0, 0))
        env = os.environ.copy()
        env.pop("COLUMNS", None)
        env.pop("LINES", None)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD_PROGRAM, str(tmp_path), str(report_w)],
            stdin=slave, stdout=slave, stderr=slave, cwd=ROOT, env=env,
            pass_fds=(report_w,), close_fds=True,
        )
        os.close(slave)
        fds.remove(slave)
        slave = -1
        os.close(report_w)
        fds.remove(report_w)
        report_w = -1

        def drain_output():
            while True:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                output.extend(chunk)

        drain_thread = threading.Thread(target=drain_output, daemon=True)
        drain_thread.start()
        pending = bytearray()
        reports = []

        def wait_for(predicate, timeout=8.0):
            deadline = time.monotonic() + timeout
            while True:
                for index, report in enumerate(reports):
                    if predicate(report):
                        return reports.pop(index)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _w, _x = select.select([report_r], [], [], remaining)
                if not ready:
                    break
                chunk = os.read(report_r, 4096)
                if not chunk:
                    break
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _sep, rest = pending.partition(b"\n")
                    pending[:] = rest
                    reports.append(json.loads(line))
            raise AssertionError(
                f"Timed out waiting for PTY report; rc={proc.poll()}, "
                f"reports={reports!r}, output={bytes(output)!r}"
            )

        def wait_key(key):
            return wait_for(lambda report: report.get("event") == "key"
                            and report.get("key") == key)

        def send(data, key):
            os.write(master, data)
            return wait_key(key)

        initial = wait_for(lambda report: report.get("event") == "redraw")
        assert initial["rendered_size"] == [90, 24]

        os.write(master, b"ac")
        wait_key("a")
        typed = wait_key("c")
        assert (typed["buf"], typed["cursor"]) == ("ac", 2)

        left = send(b"\x1b[D", "LEFT")
        assert (left["buf"], left["cursor"]) == ("ac", 1)
        inserted = send(b"b", "b")
        assert (inserted["buf"], inserted["cursor"]) == ("abc", 2)
        right = send(b"\x1b[C", "RIGHT")
        assert (right["buf"], right["cursor"]) == ("abc", 3)

        assert send(b"\x1b[D", "LEFT")["cursor"] == 2
        backspace = send(b"\x7f", "BACKSPACE")
        assert (backspace["buf"], backspace["cursor"]) == ("ac", 1)
        assert send(b"b", "b")["buf"] == "abc"
        assert send(b"\x1b[H", "HOME")["cursor"] == 0
        deleted = send(b"\x1b[3~", "DELETE")
        assert (deleted["buf"], deleted["cursor"]) == ("bc", 0)
        assert send(b"\x1b[F", "END")["cursor"] == 2
        assert send(b"a", "a")["buf"] == "bca"
        before_resize = send(b"\x1b[D", "LEFT")
        assert (before_resize["buf"], before_resize["cursor"]) == ("bca", 2)

        fcntl.ioctl(master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 20, 64, 0, 0))
        os.kill(proc.pid, signal.SIGWINCH)
        resized = wait_for(lambda report: report.get("event") == "redraw"
                           and report.get("rendered_size") == [64, 20])
        assert (resized["buf"], resized["cursor"]) == ("bca", 2)

        after_resize = send(b"X", "X")
        assert (after_resize["buf"], after_resize["cursor"]) == ("bcXa", 3)
        os.write(master, b"\x03")
        cleared = wait_for(lambda report: report.get("event") == "ctrl_c")
        assert (cleared["buf"], cleared["cursor"]) == ("", 0)

        os.write(master, b"ok")
        wait_key("o")
        wait_key("k")
        os.write(master, b"\r")
        submitted = wait_for(lambda report: report.get("event") == "submit")
        assert submitted["line"] == "ok"
        assert proc.wait(timeout=5.0) == 0
        drain_thread.join(timeout=1.0)
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        for fd in fds:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
