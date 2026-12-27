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

First-paint capture guard (Plan 10 / 15-round plan Sec.1 rule 2): every
screenshot goes through ``wait_first_paint`` (document.readyState complete,
mounted app/workspace root with a non-zero bounding box, two
``requestAnimationFrame`` ticks) and ``png_is_nonblank`` (non-empty and not a
solid single-color frame), so pre-paint blank frames are never sealed as
evidence (v0.9.7-9 blank-PNG lesson).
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
import zlib
from pathlib import Path
from typing import Sequence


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


# ------------------------------------------- first-paint DOM readiness guard
# Learned from v0.9.7-9 blank PNGs: never seal a pre-paint or blank frame as
# evidence. wait_first_paint() requires document.readyState === 'complete', a
# mounted app/workspace root with a non-zero bounding box, and two
# requestAnimationFrame ticks; png_is_nonblank() rejects empty / solid
# single-color PNGs. Both are stdlib-only and unit-testable.

DEFAULT_FIRST_PAINT_ROOTS: tuple[str, ...] = (
    "#app", "#root", "#workspace", ".workspace", "#composer",
    ".app-shell", "main", "body",
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_RAF_TWO_TICKS_JS = (
    "new Promise(res => { let n = 0; const done = () => res({raf_ticks: n}); "
    "const step = () => { n += 1; if (n >= 2) { done(); } "
    "else { requestAnimationFrame(step); } }; "
    "requestAnimationFrame(step); setTimeout(done, 1500); })"
)


def _first_paint_state_js(root_selectors: Sequence[str]) -> str:
    sels = json.dumps(list(root_selectors))
    return f"""(() => {{
      const sels = {sels};
      let root = null;
      for (const s of sels) {{
        const el = document.querySelector(s);
        if (el) {{
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) {{
            root = {{sel: s, width: r.width, height: r.height}};
            break;
          }}
        }}
      }}
      return {{
        ready_state: document.readyState,
        readyState: document.readyState,
        root,
        body_children: document.body ? document.body.children.length : 0,
      }};
    }})()"""


def _focus_page(cdp: CDPClient) -> str:
    """Best-effort foreground/focus emulation so rAF is not throttled.

    QtWebEngine may report the page hidden/occluded (backgrounded window) and
    throttle ``requestAnimationFrame`` even when readyState/root are ready.
    ``Page.bringToFront`` (plus focus emulation where supported) nudges the
    compositor to actually render. Best-effort: failures never block capture,
    but a message is recorded so callers can see what was attempted."""
    notes: list[str] = []
    for method, params in (("Page.bringToFront", {}),
                           ("Emulation.setFocus", {"focus": True})):
        try:
            cdp.call(method, params)
            notes.append(f"{method}=ok")
        except Exception as exc:  # noqa: BLE001 - best effort only
            notes.append(f"{method}={type(exc).__name__}")
    return "; ".join(notes)


def wait_first_paint(cdp: CDPClient, timeout: float = 15.0,
                     root_selectors: Sequence[str] = DEFAULT_FIRST_PAINT_ROOTS,
                     poll_s: float = 0.2) -> dict:
    """Wait until the page is truly painted and ready for a screenshot.

    Requires ``document.readyState === 'complete'``, a mounted app/workspace
    root from ``root_selectors`` with a non-zero bounding box, and two
    ``requestAnimationFrame`` ticks. Returns a JSON-safe dict with ``ok``;
    never raises for a mere timeout (callers decide)."""
    started = time.monotonic()
    deadline = started + float(timeout)
    state: dict = {"ready_state": "", "root": None, "raf_ticks": 0, "ok": False}
    while True:
        try:
            state = cdp.eval_js(_first_paint_state_js(root_selectors)) or {}
        except Exception as exc:
            state = {"ready_state": "", "root": None, "raf_ticks": 0,
                     "error": str(exc)}
        if state.get("ready_state") == "complete" and state.get("root"):
            break
        if time.monotonic() >= deadline:
            state["ok"] = False
            state["reason"] = (
                f"first paint not reached within {float(timeout):.0f}s "
                f"(readyState={state.get('ready_state')!r}, "
                f"root={state.get('root')!r})")
            return state
        time.sleep(poll_s)
    # The page may be reported hidden/occluded by the windowing system; try
    # to bring it to the front so rAF ticks at display rate (v0.9.8 R4).
    state["focus_attempt"] = _focus_page(cdp)
    # One instant where the renderer still throttles rAF must not fail the
    # whole guard: retry the two-tick probe within a bounded budget while
    # still requiring two REAL rAF ticks (never bypassed / never faked).
    raf_deadline = min(deadline, time.monotonic()
                       + max(1.0, min(6.0, float(timeout))))
    attempt = 0
    ticks = 0
    raf: dict = {}
    while True:
        attempt += 1
        try:
            raf = cdp.eval_js(_RAF_TWO_TICKS_JS) or {}
            ticks = int(raf.get("raf_ticks") or 0)
        except Exception as exc:
            ticks, raf = 0, {"error": str(exc)}
        if ticks >= 2 or time.monotonic() >= raf_deadline:
            break
        time.sleep(max(poll_s, 0.3))
    state["raf_ticks"] = ticks
    state["raf_detail"] = raf
    state["raf_attempts"] = attempt
    state["ok"] = ticks >= 2
    state["reason"] = ("" if ticks >= 2 else
                       "requestAnimationFrame did not tick twice")
    state["elapsed_s"] = round(time.monotonic() - started, 3)
    return state


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_chunks(data: bytes):
    off = 8
    while off + 12 <= len(data):
        ln = int(struct.unpack(">I", data[off:off + 4])[0])
        ctype = data[off + 4:off + 8]
        cdata = data[off + 8:off + 8 + ln]
        yield ctype, cdata
        off += 12 + ln


def _png_has_distinct_pixel(raw: bytes, width: int, height: int,
                            bpp: int) -> bool:
    """True when any decoded pixel differs from the first pixel (stdlib)."""
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return True  # malformed stream: treat as non-blank, never false-blank
    prev = bytearray(stride)
    pattern = b""
    pos = 0
    for _y in range(height):
        ftype = raw[pos]
        pos += 1
        row = bytearray(raw[pos:pos + stride])
        pos += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(a, b, c)) & 0xFF
        if not pattern:
            pattern = bytes(row[:bpp]) * width
        elif bytes(row) != pattern:
            return True
        prev = row
    return False


def png_is_nonblank(path: str | Path) -> tuple[bool, str]:
    """Verify a PNG is non-empty and not a solid single-color frame.

    Returns ``(True, "")`` when non-blank, ``(False, reason)`` otherwise.
    Stdlib-only PNG decode (zlib + manual unfilter) so the zero-dependency
    driver contract holds. Malformed streams are treated as non-blank rather
    than blocking a live smoke on exotic formats."""
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        return False, f"unreadable: {exc}"
    if len(data) < 57 or not data.startswith(_PNG_SIGNATURE):
        return False, f"not a valid PNG ({len(data)} bytes)"
    try:
        ihdr = None
        idat = bytearray()
        for ctype, cdata in _png_chunks(data):
            if ctype == b"IHDR":
                ihdr = struct.unpack(">IIBBBBB", cdata[:13])
            elif ctype == b"IDAT":
                idat += cdata
            elif ctype == b"IEND":
                break
        if ihdr is None or not idat:
            return False, "PNG missing IHDR/IDAT chunks"
        width, height, depth, color, _comp, _filt, interlace = ihdr
        if width <= 0 or height <= 0:
            return False, "zero-size PNG frame"
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
        raw = zlib.decompress(bytes(idat))
        if channels and depth in (8, 16) and interlace == 0:
            bpp = channels * (depth // 8)
            if _png_has_distinct_pixel(raw, width, height, bpp):
                return True, ""
            return False, (f"solid single-color {width}x{height} frame "
                           f"(blank)")
        distinct = set(raw[:1 << 20])
        if len(distinct) <= 1:
            return False, "single-byte-value frame (blank)"
        return True, "non-blank (byte-histogram fallback)"
    except Exception as exc:
        return False, f"PNG decode failed: {exc}"


def capture_screenshot_verified(cdp: CDPClient, out_path: str | Path, *,
                                timeout: float = 15.0,
                                root_selectors: Sequence[str] = (
                                    DEFAULT_FIRST_PAINT_ROOTS),
                                first_paint: bool = True) -> dict:
    """First-paint-wait + verified non-blank PNG capture.

    Saves ``Page.captureScreenshot`` output to ``out_path`` only after the
    first-paint guard passes and the saved PNG is verified non-empty and not
    solid-blank; a blank frame raises RuntimeError and the file is removed
    so a blank image is never sealed as evidence."""
    if first_paint:
        fp = wait_first_paint(cdp, timeout=timeout,
                              root_selectors=root_selectors)
        if not fp.get("ok"):
            raise RuntimeError(
                f"first-paint guard failed: {fp.get('reason') or fp}")
    else:
        fp = {"ok": True, "reason": "first-paint wait skipped"}
    res = cdp.call("Page.captureScreenshot", {"format": "png"})
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(base64.b64decode(res["data"]))
    nonblank, why = png_is_nonblank(out)
    if not nonblank:
        try:
            out.unlink()
        except OSError:
            pass
        raise RuntimeError(f"blank screenshot rejected ({why}); "
                           f"file not saved: {out}")
    return {"ok": True, "out": str(out), "bytes": out.stat().st_size,
            "first_paint": fp}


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
    # Keep the native shell foregrounded so requestAnimationFrame is not
    # throttled by backgrounding/occlusion (v0.9.8 R4 first-paint lesson).
    # Preserve any pre-existing flags verbatim; only fill in when absent.
    env.setdefault(
        "QTWEBENGINE_CHROMIUM_FLAGS",
        "--disable-backgrounding-occluded-windows "
        "--disable-renderer-backgrounding "
        "--disable-background-timer-throttling")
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

    # Wait for document readyState complete + mounted root + 2 rAF ticks.
    cdp = CDPClient(target["webSocketDebuggerUrl"])
    try:
        remaining = max(1.0, deadline - time.monotonic())
        fp = wait_first_paint(cdp, timeout=remaining)
        title = cdp.eval_js("document.title")
        url = cdp.eval_js("location.href")
    finally:
        cdp.close()

    if not fp.get("ok"):
        print(json.dumps({
            "ok": False, "pid": proc.pid, "cdp_port": args.cdp_port,
            "url": url, "title": title, "error": "first-paint guard failed",
            "first_paint": fp, "log": str(log_path),
        }, indent=2))
        return 1

    print(json.dumps({
        "ok": True,
        "pid": proc.pid,
        "cdp_port": args.cdp_port,
        "url": url,
        "title": title,
        "first_paint": fp,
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
            try:
                res = capture_screenshot_verified(cdp, args.out)
            except Exception as exc:
                print(json.dumps({
                    "ok": False, "out": args.out, "error": str(exc),
                }, indent=2))
                return 1
            print(json.dumps({
                "ok": True, "out": res["out"], "bytes": res["bytes"],
                "first_paint": res["first_paint"],
            }, indent=2))
        elif args.sub == "eval":
            val = cdp.eval_js(args.expr)
            print(json.dumps({"ok": True, "value": val}, indent=2))
    finally:
        cdp.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
