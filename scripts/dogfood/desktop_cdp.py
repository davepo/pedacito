#!/usr/bin/env python3
"""Zero-dependency CDP driver for the real native PySide6 QtWebEngine GUI.

Launches `pdc gui` (Tier-1 native PySide6 shell) with
`QTWEBENGINE_REMOTE_DEBUGGING=<port>` and drives the real QtWebEngine window
using Chrome DevTools Protocol over a minimal stdlib WebSocket client —
dispatching genuine mouse/keyboard input events at rendered coordinates so
modal click-swallowing, z-index, focus, console errors, and native process exit
are verified authentically.

Usage:
    python3 scripts/dogfood/desktop_cdp.py launch --pdc pdc --cdp-port 9229 --project /tmp/opencode/proj --xdg-config /tmp/opencode/xdg_cfg
    python3 desktop_cdp.py snapshot --cdp-port 9229
    python3 desktop_cdp.py click --cdp-port 9229 --selector "#settingsBtn"
    python3 desktop_cdp.py click --cdp-port 9229 --text "Stop server"
    python3 desktop_cdp.py type --cdp-port 9229 --selector "#imgGenPrompt" --text "a blue square"
    python3 desktop_cdp.py key --cdp-port 9229 --key Escape
    python3 desktop_cdp.py screenshot --cdp-port 9229 --out /tmp/opencode/desktop.png
    python3 desktop_cdp.py eval --cdp-port 9229 --expr "document.title"
    python3 desktop_cdp.py check-exit --pid 12345 --timeout 10
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class _MinimalWS:
    """Minimal RFC 6455 loopback WebSocket client using Python stdlib only."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake failed: EOF")
            buf += chunk
        header, self._leftover = buf.split(b"\r\n\r\n", 1)
        first_line = header.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in first_line:
            raise RuntimeError(f"WebSocket handshake rejected: {first_line}")
        # Validate accept key if present.
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in header:
            raise RuntimeError("WebSocket Sec-WebSocket-Accept mismatch")

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise EOFError("WebSocket closed")
            out.extend(chunk)
        return bytes(out)

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = secrets.token_bytes(4)
        header = bytearray([0x81])
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(ln) if ln else b""
            if masked:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise EOFError("WebSocket close frame")
            if opcode == 0x9:  # ping -> pong
                self._send_pong(data)
                continue
            if opcode == 0xA:
                continue
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def _send_pong(self, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        header = bytearray([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self.ws = _MinimalWS(ws_url, timeout=timeout)
        self._seq = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None) -> dict:
        self._seq += 1
        cid = self._seq
        self.ws.send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}
            self.events.append(msg)

    def eval_js(self, expr: str):
        res = self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        if res.get("exceptionDetails"):
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")

    def close(self) -> None:
        self.ws.close()


def _find_page_target(cdp_port: int) -> dict:
    url = f"http://127.0.0.1:{cdp_port}/json/list"
    with urllib.request.urlopen(url, timeout=3.0) as resp:
        targets = json.loads(resp.read().decode("utf-8"))
    for t in targets:
        if t.get("type") == "page" and str(t.get("url", "")).startswith("http://127.0.0.1"):
            return t
    for t in targets:
        if t.get("type") == "page":
            return t
    raise RuntimeError(f"No page target found on CDP port {cdp_port}")


def _mouse_click(cdp: CDPClient, x: float, y: float) -> None:
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})


def _locate(cdp: CDPClient, selector: str = "", text: str = "") -> dict:
    js = f"""(() => {{
      const sel = {json.dumps(selector)};
      const txt = {json.dumps(text)}.trim().toLowerCase();
      let el = null;
      if (sel) {{
        el = document.querySelector(sel);
      }} else if (txt) {{
        const cands = Array.from(document.querySelectorAll('button, a, [role="button"], [role="menuitem"], label'));
        el = cands.find(e => (e.innerText || e.textContent || '').trim().toLowerCase() === txt)
          || cands.find(e => (e.innerText || e.textContent || '').trim().toLowerCase().includes(txt));
      }}
      if (!el) return {{ found: false }};
      el.scrollIntoView({{ block: 'center', inline: 'center' }});
      const r = el.getBoundingClientRect();
      return {{
        found: true,
        tag: el.tagName,
        id: el.id || '',
        text: (el.innerText || el.textContent || '').trim().slice(0, 80),
        disabled: !!el.disabled,
        x: r.left + r.width / 2,
        y: r.top + r.height / 2,
        width: r.width,
        height: r.height,
      }};
    }})()"""
    return cdp.eval_js(js)


def _cmd_launch(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    env["QTWEBENGINE_REMOTE_DEBUGGING"] = str(args.cdp_port)
    if args.xdg_config:
        env["XDG_CONFIG_HOME"] = args.xdg_config
    if args.xdg_state:
        env["XDG_STATE_HOME"] = args.xdg_state
    env.setdefault("PEDACITO_CHECK_FOR_UPDATES", "0")

    cmd = [args.pdc, "gui", "--port", str(args.gui_port)]
    if args.profile:
        cmd += ["--profile", args.profile]
    if args.project:
        cmd.append(args.project)

    log_path = Path(args.log or f"/tmp/opencode/desktop_cdp_{args.cdp_port}.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_f = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )

    deadline = time.monotonic() + float(args.timeout)
    target = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_f.close()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            print(json.dumps({"ok": False, "error": f"pdc gui exited early ({proc.returncode})", "log_tail": tail}))
            return 1
        try:
            t = _find_page_target(args.cdp_port)
            if t.get("webSocketDebuggerUrl"):
                target = t
                break
        except Exception:
            pass
        time.sleep(0.25)

    if target is None:
        print(json.dumps({"ok": False, "pid": proc.pid, "error": "Timed out waiting for QtWebEngine CDP target", "log": str(log_path)}))
        return 1

    # Wait briefly for document readyState complete.
    cdp = CDPClient(target["webSocketDebuggerUrl"])
    try:
        while time.monotonic() < deadline:
            rs = cdp.eval_js("document.readyState")
            if rs == "complete":
                break
            time.sleep(0.2)
        title = cdp.eval_js("document.title")
        url = cdp.eval_js("location.href")
    finally:
        cdp.close()

    print(json.dumps({
        "ok": True,
        "pid": proc.pid,
        "cdp_port": args.cdp_port,
        "url": url,
        "title": title,
        "log": str(log_path),
    }, indent=2))
    return 0


def _connect(cdp_port: int) -> CDPClient:
    t = _find_page_target(cdp_port)
    return CDPClient(t["webSocketDebuggerUrl"])


def main() -> int:
    ap = argparse.ArgumentParser(description="Real PySide6 QtWebEngine CDP driver")
    sub = ap.add_subparsers(dest="sub", required=True)

    p_l = sub.add_parser("launch")
    p_l.add_argument("--pdc", default=shutil.which("pdc") or "pdc")
    p_l.add_argument("--cdp-port", type=int, default=9229)
    p_l.add_argument("--gui-port", type=int, default=0)
    p_l.add_argument("--project", default="")
    p_l.add_argument("--profile", default="")
    p_l.add_argument("--xdg-config", default="")
    p_l.add_argument("--xdg-state", default="")
    p_l.add_argument("--log", default="")
    p_l.add_argument("--timeout", type=float, default=30.0)

    p_s = sub.add_parser("snapshot")
    p_s.add_argument("--cdp-port", type=int, default=9229)

    p_c = sub.add_parser("click")
    p_c.add_argument("--cdp-port", type=int, default=9229)
    p_c.add_argument("--selector", default="")
    p_c.add_argument("--text", default="")

    p_t = sub.add_parser("type")
    p_t.add_argument("--cdp-port", type=int, default=9229)
    p_t.add_argument("--selector", required=True)
    p_t.add_argument("--text", required=True)
    p_t.add_argument("--enter", action="store_true")

    p_k = sub.add_parser("key")
    p_k.add_argument("--cdp-port", type=int, default=9229)
    p_k.add_argument("--key", required=True)

    p_shot = sub.add_parser("screenshot")
    p_shot.add_argument("--cdp-port", type=int, default=9229)
    p_shot.add_argument("--out", required=True)

    p_ev = sub.add_parser("eval")
    p_ev.add_argument("--cdp-port", type=int, default=9229)
    p_ev.add_argument("--expr", required=True)

    p_ex = sub.add_parser("check-exit")
    p_ex.add_argument("--pid", type=int, required=True)
    p_ex.add_argument("--timeout", type=float, default=10.0)
    p_ex.add_argument("--kill-if-stuck", action="store_true")

    args = ap.parse_args()

    if args.sub == "launch":
        return _cmd_launch(args)

    if args.sub == "check-exit":
        deadline = time.monotonic() + float(args.timeout)
        exited = False
        while time.monotonic() < deadline:
            try:
                os.kill(args.pid, 0)
            except ProcessLookupError:
                exited = True
                break
            except PermissionError:
                pass
            time.sleep(0.2)
        killed = False
        if not exited and args.kill_if_stuck:
            try:
                os.kill(args.pid, signal.SIGTERM)
                time.sleep(0.5)
                os.kill(args.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            killed = True
        print(json.dumps({"ok": exited, "pid": args.pid, "exited": exited, "killed_after_hang": killed}, indent=2))
        return 0 if exited else 1

    cdp = _connect(args.cdp_port)
    try:
        if args.sub == "snapshot":
            snap = cdp.eval_js("""(() => {
              const overlays = Array.from(document.querySelectorAll('.overlay')).map(ov => ({
                title: (ov.querySelector('.modal-head h3') || {}).textContent || '',
                buttons: Array.from(ov.querySelectorAll('.modal-foot button')).map(b => ({
                  text: (b.textContent || '').trim(),
                  disabled: !!b.disabled,
                  cls: b.className || '',
                })),
                text: (ov.innerText || '').trim().slice(0, 600),
              }));
              const buttons = Array.from(document.querySelectorAll('button')).filter(b => {
                const r = b.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              }).slice(0, 45).map(b => ({
                id: b.id || '',
                text: (b.innerText || b.textContent || '').trim().slice(0, 40),
                disabled: !!b.disabled,
              }));
              return {
                url: location.href,
                title: document.title,
                overlay_count: overlays.length,
                overlays,
                visible_buttons: buttons,
                body_excerpt: (document.body.innerText || '').trim().slice(0, 1200),
              };
            })()""")
            print(json.dumps({"ok": True, "snapshot": snap}, indent=2))
        elif args.sub == "click":
            loc = _locate(cdp, args.selector, args.text)
            if not loc.get("found"):
                print(json.dumps({"ok": False, "error": "Element not found", "selector": args.selector, "text": args.text}))
                return 1
            _mouse_click(cdp, loc["x"], loc["y"])
            print(json.dumps({"ok": True, "clicked": loc}, indent=2))
        elif args.sub == "type":
            loc = _locate(cdp, args.selector, "")
            if not loc.get("found"):
                print(json.dumps({"ok": False, "error": f"Element not found: {args.selector}"}))
                return 1
            _mouse_click(cdp, loc["x"], loc["y"])
            cdp.call("Input.insertText", {"text": args.text})
            if args.enter:
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            print(json.dumps({"ok": True, "typed_into": loc}, indent=2))
        elif args.sub == "key":
            vk = {"Escape": 27, "Enter": 13, "Tab": 9}.get(args.key, 0)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": args.key, "code": args.key, "windowsVirtualKeyCode": vk})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": args.key, "code": args.key, "windowsVirtualKeyCode": vk})
            print(json.dumps({"ok": True, "key": args.key}, indent=2))
        elif args.sub == "screenshot":
            res = cdp.call("Page.captureScreenshot", {"format": "png"})
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(base64.b64decode(res["data"]))
            print(json.dumps({"ok": True, "out": str(out), "bytes": out.stat().st_size}, indent=2))
        elif args.sub == "eval":
            val = cdp.eval_js(args.expr)
            print(json.dumps({"ok": True, "value": val}, indent=2))
    finally:
        cdp.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
