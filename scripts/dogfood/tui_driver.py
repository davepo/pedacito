#!/usr/bin/env python3
"""Zero-dependency interactive PTY driver for real Pedacito TUI dogfooding.

Lets an agent (or human script) launch `pdc tui` inside a real pseudo-terminal,
send real keystrokes turn-by-turn over a local Unix socket, inspect rendered
screen text, test Ctrl-C / Escape / Shift+Tab / F3 / slash commands, and verify
clean exit and terminal echo restoration.

Usage:
    python3 scripts/dogfood/tui_driver.py start --session s1 --cmd "pdc tui /tmp/opencode/proj" --xdg-config /tmp/opencode/xdg_cfg
    python3 tui_driver.py screen --session s1 [--tail 60]
    python3 tui_driver.py wait --session s1 --text "pedacito" --timeout 15
    python3 tui_driver.py send --session s1 --text "/help" --enter
    python3 tui_driver.py key --session s1 --key ctrl-c   # enter|esc|tab|shift-tab|f3|ctrl-c|ctrl-d|up|down
    python3 tui_driver.py status --session s1
    python3 tui_driver.py stop --session s1
    python3 tui_driver.py clone-config --dest /tmp/opencode/dogfood-xdg
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

SOCK_DIR = Path("/tmp/opencode/tui_driver")

# Strip ANSI CSI, OSC, and single-char ESC sequences for readable screen text.
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b\[[0-?]*[ -/]*[@-~]"           # CSI
    r"|\x1b[@-Z\\-_]"                     # 2-byte ESC
)

_KEYS = {
    "enter": b"\r",
    "esc": b"\x1b",
    "escape": b"\x1b",
    "tab": b"\t",
    "shift-tab": b"\x1b[Z",
    "f3": b"\x1bOR",
    "ctrl-c": b"\x03",
    "ctrl-d": b"\x04",
    "ctrl-l": b"\x0c",
    "up": b"\x1b[A",
    "down": b"\x1b[B",
    "right": b"\x1b[C",
    "left": b"\x1b[D",
    "pgup": b"\x1b[5~",
    "pgdn": b"\x1b[6~",
    "backspace": b"\x7f",
}


_CSI_RE = re.compile(r"\x1b\[([0-?]*[ -/]*[@-~])")


class VT100Screen:
    """Minimal stdlib 2D VT100 screen buffer so full-screen TUIs render
    accurately as a rows x cols canvas (with SGR presence stats)."""

    def __init__(self, rows: int, cols: int) -> None:
        self.rows = max(1, rows)
        self.cols = max(1, cols)
        self.grid: list[list[str]] = [[" "] * self.cols for _ in range(self.rows)]
        self.r = 0
        self.c = 0
        self._buf = ""
        self.sgr_count = 0
        self.alt_screen = False

    def _clear_all(self) -> None:
        self.grid = [[" "] * self.cols for _ in range(self.rows)]

    def _clear_line(self, mode: int) -> None:
        row = self.grid[self.r]
        if mode == 0:
            for i in range(self.c, self.cols):
                row[i] = " "
        elif mode == 1:
            for i in range(0, min(self.c + 1, self.cols)):
                row[i] = " "
        elif mode == 2:
            for i in range(self.cols):
                row[i] = " "

    def _scroll_up(self) -> None:
        self.grid.pop(0)
        self.grid.append([" "] * self.cols)

    def feed(self, text: str) -> None:
        s = self._buf + text
        self._buf = ""
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._buf = s[i:]
                    break
                nxt = s[i + 1]
                if nxt == "[":
                    # Find final byte 0x40..0x7E
                    j = i + 2
                    while j < n and not (0x40 <= ord(s[j]) <= 0x7E):
                        j += 1
                    if j >= n:
                        self._buf = s[i:]
                        break
                    params_str = s[i + 2 : j]
                    cmd = s[j]
                    self._handle_csi(params_str, cmd)
                    i = j + 1
                    continue
                if nxt == "]":
                    # OSC terminated by BEL or ST
                    bel = s.find("\x07", i + 2)
                    st = s.find("\x1b\\", i + 2)
                    ends = [p for p in (bel, st) if p != -1]
                    if not ends:
                        self._buf = s[i:]
                        break
                    end = min(ends)
                    i = end + (2 if end == st else 1)
                    continue
                # 2-byte escape
                i += 2
                continue
            if ch == "\r":
                self.c = 0
            elif ch == "\n":
                if self.r + 1 < self.rows:
                    self.r += 1
                else:
                    self._scroll_up()
            elif ch == "\b":
                if self.c > 0:
                    self.c -= 1
            elif ch == "\t":
                self.c = min(self.cols - 1, ((self.c // 8) + 1) * 8)
            elif ord(ch) >= 32:
                if self.c >= self.cols:
                    self.c = 0
                    if self.r + 1 < self.rows:
                        self.r += 1
                    else:
                        self._scroll_up()
                self.grid[self.r][self.c] = ch
                self.c += 1
            i += 1

    def _handle_csi(self, params_str: str, cmd: str) -> None:
        private = params_str.startswith("?")
        clean = params_str.lstrip("?><!")
        nums: list[int] = []
        if clean:
            for part in clean.split(";"):
                try:
                    nums.append(int(part) if part else 0)
                except ValueError:
                    nums.append(0)
        p1 = nums[0] if len(nums) >= 1 else 0
        p2 = nums[1] if len(nums) >= 2 else 0

        if private and cmd in ("h", "l"):
            if 1049 in nums or 47 in nums or 1047 in nums:
                self.alt_screen = (cmd == "h")
                self._clear_all()
                self.r = 0
                self.c = 0
            return
        if cmd in ("H", "f"):
            self.r = max(0, min(self.rows - 1, (p1 or 1) - 1))
            self.c = max(0, min(self.cols - 1, (p2 or 1) - 1))
        elif cmd == "A":
            self.r = max(0, self.r - (p1 or 1))
        elif cmd == "B":
            self.r = min(self.rows - 1, self.r + (p1 or 1))
        elif cmd == "C":
            self.c = min(self.cols - 1, self.c + (p1 or 1))
        elif cmd == "D":
            self.c = max(0, self.c - (p1 or 1))
        elif cmd == "G":
            self.c = max(0, min(self.cols - 1, (p1 or 1) - 1))
        elif cmd == "J":
            if p1 in (2, 3):
                self._clear_all()
            elif p1 == 0:
                self._clear_line(0)
                for rr in range(self.r + 1, self.rows):
                    self.grid[rr] = [" "] * self.cols
            elif p1 == 1:
                self._clear_line(1)
                for rr in range(0, self.r):
                    self.grid[rr] = [" "] * self.cols
        elif cmd == "K":
            self._clear_line(p1)
        elif cmd == "m":
            self.sgr_count += 1

    def render(self) -> str:
        return "\n".join("".join(row).rstrip() for row in self.grid)


def strip_ansi(text: str) -> str:
    cleaned = _ANSI_RE.sub("", text)
    # Normalize CR-only progress rewrites line by line while preserving newlines.
    out_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        if "\r" in raw_line:
            parts = raw_line.split("\r")
            # Keep last non-empty overwrite, or empty if all empty.
            chosen = ""
            for p in parts:
                if p:
                    chosen = p
            out_lines.append(chosen)
        else:
            out_lines.append(raw_line)
    return "\n".join(out_lines)


def _sock_path(session: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", session).strip("_") or "default"
    return SOCK_DIR / f"{safe}.sock"


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _echo_enabled(fd: int) -> bool | None:
    try:
        attrs = termios.tcgetattr(fd)
        return bool(attrs[3] & termios.ECHO)
    except OSError:
        return None


def _run_daemon(
    session: str,
    cmd: list[str],
    cwd: str,
    rows: int,
    cols: int,
    xdg_config: str,
    xdg_state: str,
) -> None:
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    sock_path = _sock_path(session)
    if sock_path.exists():
        sock_path.unlink()

    env = dict(os.environ)
    env.setdefault("TERM", "xterm-256color")
    env["COLUMNS"] = str(cols)
    env["LINES"] = str(rows)
    if xdg_config:
        env["XDG_CONFIG_HOME"] = xdg_config
    if xdg_state:
        env["XDG_STATE_HOME"] = xdg_state

    master_fd, slave_fd = pty.openpty()
    _set_winsize(slave_fd, rows, cols)

    proc = subprocess.Popen(
        cmd,
        cwd=cwd or None,
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave_fd)

    buf_lock = threading.Lock()
    raw_chunks: list[str] = []
    vt = VT100Screen(rows, cols)
    max_chars = 400_000
    stop_event = threading.Event()
    exit_info: dict[str, object] = {"returncode": None, "echo_restored": None}

    def reader() -> None:
        try:
            while not stop_event.is_set():
                try:
                    r, _, _ = select.select([master_fd], [], [], 0.1)
                except (OSError, ValueError):
                    break
                if r:
                    try:
                        data = os.read(master_fd, 8192)
                    except OSError:
                        break
                    if not data:
                        break
                    text = data.decode("utf-8", errors="replace")
                    with buf_lock:
                        vt.feed(text)
                        raw_chunks.append(text)
                        total = sum(len(c) for c in raw_chunks)
                        while total > max_chars and len(raw_chunks) > 1:
                            dropped = raw_chunks.pop(0)
                            total -= len(dropped)
                if proc.poll() is not None:
                    # Drain remaining bytes briefly.
                    end = time.monotonic() + 0.2
                    while time.monotonic() < end:
                        try:
                            r2, _, _ = select.select([master_fd], [], [], 0.05)
                            if not r2:
                                break
                            data = os.read(master_fd, 8192)
                            if not data:
                                break
                            with buf_lock:
                                chunk_txt = data.decode("utf-8", errors="replace")
                                vt.feed(chunk_txt)
                                raw_chunks.append(chunk_txt)
                        except OSError:
                            break
                    break
        finally:
            # On Linux a clean child exit surfaces as EIO or b"" from
            # os.read(master_fd), which exits the loop above; always record
            # the final status and terminal echo state before returning.
            deadline = time.monotonic() + 0.5
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            exit_info["returncode"] = proc.returncode
            exit_info["echo_restored"] = _echo_enabled(master_fd)

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    srv.listen(8)
    srv.settimeout(0.5)

    def current_text() -> str:
        with buf_lock:
            return "".join(raw_chunks)

    running = True
    try:
        while running:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                req = json.loads(data.decode("utf-8"))
                act = req.get("action")
                resp: dict[str, object] = {"ok": True}

                if act == "status":
                    rc = proc.poll()
                    echo_restored = (
                        _echo_enabled(master_fd)
                        if rc is None or exit_info["echo_restored"] is None
                        else exit_info["echo_restored"]
                    )
                    resp.update(
                        pid=proc.pid,
                        alive=rc is None,
                        returncode=rc,
                        echo_restored=echo_restored,
                        bytes_captured=len(current_text()),
                    )
                elif act == "frame":
                    with buf_lock:
                        rendered = vt.render()
                        sgr_count = vt.sgr_count
                        alt_screen = vt.alt_screen
                        cur_r, cur_c = vt.r, vt.c
                    resp.update(
                        rows=rows,
                        cols=cols,
                        cursor=[cur_r, cur_c],
                        alt_screen=alt_screen,
                        sgr_count=sgr_count,
                        frame=rendered,
                        alive=proc.poll() is None,
                        returncode=proc.returncode,
                    )
                elif act == "screen":
                    raw = current_text()
                    plain = strip_ansi(raw)
                    tail = int(req.get("tail") or 0)
                    if tail > 0:
                        lines = plain.splitlines()
                        plain = "\n".join(lines[-tail:])
                    with buf_lock:
                        frame_text = vt.render()
                    resp["text"] = plain
                    resp["frame"] = frame_text
                    if req.get("raw"):
                        resp["raw"] = raw[-16000:]
                    resp["alive"] = proc.poll() is None
                    resp["returncode"] = proc.returncode
                elif act == "clear_buffer":
                    with buf_lock:
                        raw_chunks.clear()
                elif act == "send":
                    payload = req.get("text", "").encode("utf-8")
                    if req.get("enter"):
                        payload += b"\r"
                    try:
                        os.write(master_fd, payload)
                    except OSError as exc:
                        resp = {"ok": False, "error": str(exc)}
                elif act == "key":
                    k = str(req.get("key", "")).lower()
                    if k not in _KEYS:
                        resp = {"ok": False, "error": f"Unknown key {k!r}"}
                    else:
                        try:
                            os.write(master_fd, _KEYS[k])
                        except OSError as exc:
                            resp = {"ok": False, "error": str(exc)}
                elif act == "wait":
                    needle = str(req.get("text", ""))
                    timeout = float(req.get("timeout", 15.0))
                    deadline = time.monotonic() + timeout
                    matched = False
                    while time.monotonic() < deadline:
                        if needle in strip_ansi(current_text()):
                            matched = True
                            break
                        if proc.poll() is not None:
                            matched = needle in strip_ansi(current_text())
                            break
                        time.sleep(0.1)
                    plain = strip_ansi(current_text())
                    resp.update(
                        matched=matched,
                        alive=proc.poll() is None,
                        returncode=proc.returncode,
                        tail="\n".join(plain.splitlines()[-40:]),
                    )
                elif act == "stop":
                    timeout = float(req.get("timeout", 5.0))
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                        except OSError:
                            pass
                        deadline = time.monotonic() + timeout
                        while proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.1)
                        if proc.poll() is None:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except OSError:
                                pass
                            proc.wait(timeout=2)
                    rc = proc.poll()
                    resp.update(
                        returncode=rc,
                        echo_restored=exit_info["echo_restored"]
                        if exit_info["echo_restored"] is not None
                        else _echo_enabled(master_fd),
                    )
                    running = False
                else:
                    resp = {"ok": False, "error": f"Unknown action {act!r}"}

                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass


def _rpc(session: str, req: dict[str, object]) -> dict[str, object]:
    sock_path = _sock_path(session)
    if not sock_path.exists():
        return {"ok": False, "error": f"Session {session!r} is not running ({sock_path})"}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(float(req.get("timeout", 15.0)) + 5.0)
        s.connect(str(sock_path))
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8"))


def _clone_config(dest: Path) -> dict[str, object]:
    src = Path.home() / ".config" / "pedacito"
    dst_cfg = dest / "xdg_config"
    dst_state = dest / "xdg_state"
    dst_pdc = dst_cfg / "pedacito"
    dst_cfg.mkdir(parents=True, exist_ok=True)
    dst_state.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    os.chmod(dst_cfg, 0o700)
    os.chmod(dst_state, 0o700)
    copied = False
    if src.is_dir():
        if dst_pdc.exists():
            shutil.rmtree(dst_pdc)
        shutil.copytree(src, dst_pdc)
        copied = True
    return {
        "ok": True,
        "xdg_config": str(dst_cfg),
        "xdg_state": str(dst_state),
        "copied_user_config": copied,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Interactive PTY driver for Pedacito TUI dogfooding")
    sub = ap.add_subparsers(dest="sub", required=True)

    p_start = sub.add_parser("start")
    p_start.add_argument("--session", required=True)
    p_start.add_argument("--cmd", required=True, help="Shell-quoted command to run in PTY")
    p_start.add_argument("--cwd", default="")
    p_start.add_argument("--rows", type=int, default=36)
    p_start.add_argument("--cols", type=int, default=120)
    p_start.add_argument("--xdg-config", default="")
    p_start.add_argument("--xdg-state", default="")

    p_daemon = sub.add_parser("_daemon")
    p_daemon.add_argument("--session", required=True)
    p_daemon.add_argument("--cmd", required=True)
    p_daemon.add_argument("--cwd", default="")
    p_daemon.add_argument("--rows", type=int, default=36)
    p_daemon.add_argument("--cols", type=int, default=120)
    p_daemon.add_argument("--xdg-config", default="")
    p_daemon.add_argument("--xdg-state", default="")

    p_scr = sub.add_parser("screen")
    p_scr.add_argument("--session", required=True)
    p_scr.add_argument("--tail", type=int, default=80)
    p_scr.add_argument("--raw", action="store_true")

    p_frm = sub.add_parser("frame")
    p_frm.add_argument("--session", required=True)

    p_send = sub.add_parser("send")
    p_send.add_argument("--session", required=True)
    p_send.add_argument("--text", default="")
    p_send.add_argument("--enter", action="store_true")

    p_key = sub.add_parser("key")
    p_key.add_argument("--session", required=True)
    p_key.add_argument("--key", required=True, choices=sorted(_KEYS))

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("--session", required=True)
    p_wait.add_argument("--text", required=True)
    p_wait.add_argument("--timeout", type=float, default=15.0)

    p_stat = sub.add_parser("status")
    p_stat.add_argument("--session", required=True)

    p_clr = sub.add_parser("clear-buffer")
    p_clr.add_argument("--session", required=True)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--session", required=True)
    p_stop.add_argument("--timeout", type=float, default=5.0)

    p_clone = sub.add_parser("clone-config")
    p_clone.add_argument("--dest", required=True)

    args = ap.parse_args()

    if args.sub == "_daemon":
        _run_daemon(
            args.session,
            shlex.split(args.cmd),
            args.cwd,
            args.rows,
            args.cols,
            args.xdg_config,
            args.xdg_state,
        )
        return 0

    if args.sub == "clone-config":
        print(json.dumps(_clone_config(Path(args.dest)), indent=2))
        return 0

    if args.sub == "start":
        sock_path = _sock_path(args.session)
        if sock_path.exists():
            print(json.dumps({"ok": False, "error": f"Session {args.session!r} already exists"}))
            return 1
        daemon_cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "_daemon",
            "--session",
            args.session,
            "--cmd",
            args.cmd,
            "--cwd",
            args.cwd,
            "--rows",
            str(args.rows),
            "--cols",
            str(args.cols),
            "--xdg-config",
            args.xdg_config,
            "--xdg-state",
            args.xdg_state,
        ]
        subprocess.Popen(
            daemon_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if sock_path.exists():
                res = _rpc(args.session, {"action": "status"})
                print(json.dumps(res, indent=2))
                return 0 if res.get("ok") else 1
            time.sleep(0.05)
        print(json.dumps({"ok": False, "error": "Timed out starting TUI daemon"}))
        return 1

    action_map = {
        "screen": {"action": "screen", "tail": getattr(args, "tail", 80), "raw": getattr(args, "raw", False)},
        "frame": {"action": "frame"},
        "send": {"action": "send", "text": getattr(args, "text", ""), "enter": getattr(args, "enter", False)},
        "key": {"action": "key", "key": getattr(args, "key", "")},
        "wait": {"action": "wait", "text": getattr(args, "text", ""), "timeout": getattr(args, "timeout", 15.0)},
        "status": {"action": "status"},
        "clear-buffer": {"action": "clear_buffer"},
        "stop": {"action": "stop", "timeout": getattr(args, "timeout", 5.0)},
    }
    res = _rpc(args.session, action_map[args.sub])
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
