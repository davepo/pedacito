"""WP-9200.6 — TUI transcript/sidebar cleanliness, responsive chrome,
overlay scrolling, interactive reliability and real PTY regressions.

Real boundaries: real ``pty`` + 2D VT100 canvas (``scripts/dogfood/tui_driver.py``),
real local HTTP server for Ctrl-C cancellation, real SessionStore/checkpoints
for ``/rewind``, and the real ``LLMClient`` for lazy-client stream settings.
"""
from __future__ import annotations

import codecs
import io
import json
import os
import re
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

if sys.platform != "win32":
    import fcntl
    import pty
    import termios
else:
    fcntl = pty = termios = None  # type: ignore[assignment]

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts" / "dogfood"))

if sys.platform != "win32":
    from tui_driver import VT100Screen  # noqa: E402
else:
    VT100Screen = None  # type: ignore[assignment]

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import loop  # noqa: E402
from pedacito import session_store  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.tui import TuiSession, _display_width  # noqa: E402
from pedacito.tui.common import _wrap_ansi_text  # noqa: E402


class _FakeClient:
    last_prompt_tokens = 10
    last_completion_tokens = 2
    last_tok_per_s = 5.0
    avg_tok_per_s = 5.0
    context_tokens = 32768
    active_model_role = "worker"
    stats = {
        "calls": 1, "prompt_tokens": 10, "completion_tokens": 2,
        "cached_tokens": 0, "cache_write_tokens": 0, "seconds": 1.0,
        "cost": 0.0, "by_site": {},
    }

    def __init__(self):
        self.cancel_event = None
        self.cancelled = 0
        self.echo_stream = True

    def telemetry(self):
        return {
            "last_prompt_tokens": 10,
            "last_completion_tokens": 2,
            "last_tok_per_s": 5.0,
            "avg_tok_per_s": 5.0,
            "context_tokens": 32768,
            "context_utilization_pct": 0.1,
            "session_prompt_tokens": 10,
            "session_completion_tokens": 2,
            "cache_hit_pct": 0.0,
            "active_model_role": "worker",
            "ttft_s": 0.1,
            "prefill_tok_per_sec": 100.0,
            "decode_tok_per_sec": 5.0,
        }

    def set_cancel_event(self, event):
        self.cancel_event = event

    def cancel(self):
        self.cancelled += 1


def _cfg(**overrides) -> Config:
    cfg = Config(check_for_updates=False)
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = False
    cfg.auto_evict_servers = False
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _headless_session(tmp_path, *, width=80, height=24, lang="en",
                      cfg=None, client=None):
    return TuiSession(
        tmp_path,
        cfg or _cfg(),
        client=client if client is not None else _FakeClient(),
        headless=True,
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        width=width,
        height=height,
        lang=lang,
    )


class _PtyHarness:
    """Real PTY + 2D VT100 canvas session running in a background thread."""

    def __init__(self, root, *, rows=24, cols=80, lang="en", cfg=None,
                 client=None, screen_reader=False, real_client=False):
        self.root = Path(root)
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))
        self.stdin = os.fdopen(
            os.dup(self.slave), "r", encoding="utf-8", errors="replace",
            closefd=True)
        self.stdout = os.fdopen(
            os.dup(self.slave), "w", encoding="utf-8", closefd=True)
        effective_client = None if real_client else (
            client if client is not None else _FakeClient())
        self.session = TuiSession(
            self.root,
            cfg or _cfg(),
            client=effective_client,
            headless=False,
            stdin=self.stdin,
            stdout=self.stdout,
            width=cols,
            height=rows,
            lang=lang,
            screen_reader=screen_reader,
        )
        self.rows, self.cols = rows, cols
        self.vt = VT100Screen(rows, cols)
        self.raw_chunks: list[str] = []
        self._stop = threading.Event()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        os.set_blocking(self.master, False)
        self._drain_thread = threading.Thread(
            target=self._drain, name="wp9200f-pty-drain", daemon=True)
        self._drain_thread.start()
        self.result: dict = {}

        def run_loop():
            try:
                self.result["rc"] = self.session.run()
            finally:
                self.result["done"] = True

        self._run_thread = threading.Thread(
            target=run_loop, name="wp9200f-pty-tui", daemon=True)
        self._run_thread.start()

    def _drain(self):
        while not self._stop.is_set():
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                time.sleep(0.005)
                continue
            except OSError:
                break
            if not data:
                break
            text = self._decoder.decode(data)
            if text:
                self.raw_chunks.append(text)
                self.vt.feed(text)

    def write(self, data: bytes):
        os.write(self.master, data)

    def send_line(self, line: str):
        self.write(line.encode("utf-8") + b"\r")

    def canvas(self) -> str:
        return self.vt.render()

    def raw_text(self) -> str:
        return "".join(self.raw_chunks)

    def wait_canvas(self, text: str, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.canvas():
                return True
            time.sleep(0.02)
        return False

    def wait_raw(self, text: str, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.raw_text():
                return True
            time.sleep(0.02)
        return False

    def wait_prompt(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            lines = self.canvas().splitlines()
            if lines and lines[-1].startswith("pdc tui ("):
                return True
            time.sleep(0.02)
        return False

    def echo_enabled(self) -> bool:
        return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

    def wait_exit(self, timeout: float = 6.0) -> bool:
        self._run_thread.join(timeout)
        return not self._run_thread.is_alive()

    def close(self):
        if self._run_thread.is_alive():
            try:
                self.session._quit = True
                self.session._quitting = True
                self._run_thread.join(1.5)
            except Exception:
                pass
        try:
            self.session.close()
        except Exception:
            pass
        self._stop.set()
        self._drain_thread.join(1.0)
        for stream in (self.stdin, self.stdout):
            try:
                stream.close()
            except Exception:
                pass
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# 1. Transcript formatting & hanging gutter
# --------------------------------------------------------------------------- #

def test_role_glyph_only_on_first_line_and_hanging_continuation_indent(tmp_path):
    session = _headless_session(tmp_path, width=44)
    try:
        session.append(
            "A first paragraph with enough words to wrap cleanly across the "
            "transcript width.\n\n"
            "Second paragraph after a blank break.\n"
            "```python\nprint('hello')\n```\n"
            "- a bullet line with enough words to wrap onto a continuation row",
            "assistant",
        )
        session.append(
            "\u00bb user question with enough words to wrap onto a second row",
            "user",
        )
        rows = session._all_transcript_rows(43)
        assert sum("\u25c6" in row for row in rows) == 1
        assert sum("\u00bb" in row for row in rows) == 1
        assert rows[0].startswith("\u25c6 ")
        # Blank paragraph break is truly blank: no glyph and no gutter stamp.
        blank_idx = rows.index("")
        assert blank_idx > 0
        assert rows[blank_idx + 1].startswith("  Second paragraph")
        # Code fence lines never receive the role glyph.
        fence_rows = [r for r in rows if "```" in r]
        assert fence_rows and all("\u25c6" not in r for r in fence_rows)
        # Wrapped continuations keep the two-cell gutter (and the list hang).
        assert any(r.startswith("  wrap cleanly") for r in rows)
        assert all(_display_width(r) <= 43 for r in rows)
        # Blank row separates the assistant turn from the user turn.
        user_idx = next(i for i, r in enumerate(rows) if r.startswith("\u00bb "))
        assert rows[user_idx - 1] == ""
    finally:
        session.close()


def test_wrap_ansi_text_subsequent_indent_respects_width_and_style():
    text = "\x1b[1m\u25c6 alpha beta gamma delta epsilon zeta eta\x1b[0m"
    rows = _wrap_ansi_text(text, 20, subsequent_indent="  ")
    assert len(rows) >= 2
    assert rows[0].startswith("\x1b[1m")
    for row in rows[1:]:
        assert row.startswith("  ")
    assert all(_display_width(row) <= 20 for row in rows)
    assert all("\u25c6" not in row for row in rows[1:])


def test_profiles_checkpoints_and_compact_render_cleanly_narrow(tmp_path):
    (tmp_path / "alpha.py").write_text("A = 1\n", encoding="utf-8")
    checkpoints_mod.create_checkpoint(
        tmp_path,
        "a long user prompt describing a multi-file change that must stay "
        "readable in an 80-column transcript",
        mode="task",
    )
    (tmp_path / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    checkpoints_mod.create_checkpoint(tmp_path, "second edit", mode="task")

    cfg = _cfg(profiles={
        "default": {"model": "qwen3-coder",
                    "base_url": "http://127.0.0.1:1234/v1"},
        "fast": {"model": "qwen3-4b",
                 "base_url": "http://127.0.0.1:1234/v1"},
    })
    session = _headless_session(tmp_path, width=80, height=30, cfg=cfg)
    try:
        session.handle_line("/profiles")
        profile_text = session.transcript[-1][1]
        assert "default" in profile_text and "fast" in profile_text
        assert "qwen3-4b" in profile_text
        for line in session._wrap_transcript_line("system", profile_text, 79):
            assert _display_width(line) <= 79

        session.handle_line("/checkpoints")
        cp_text = session.transcript[-1][1]
        assert "cp_" in cp_text and "second edit" in cp_text
        assert "multi-file change" in cp_text
        rows = session._wrap_transcript_line("system", cp_text, 79)
        assert all(_display_width(row) <= 79 for row in rows)
        # Continuation rows keep the gutter instead of collapsing to column 0.
        assert all(row.startswith(" ") for row in rows)

        session.handle_line("/compact")
        compact_text = "\n".join(t for _k, t in session.transcript[-2:])
        assert "consolidated:" in compact_text
        assert "next task starts from the handoff" in compact_text
        assert "# " not in compact_text and "## " not in compact_text
        for line in session._wrap_transcript_line(
                "receipt", session.transcript[-1][1], 79):
            assert _display_width(line) <= 79
    finally:
        session.close()


def test_how_and_btw_overlays_render_markdown_cleanly_and_scroll(tmp_path,
                                                               monkeypatch):
    long_answer = (
        "# Answer heading\n\n"
        "**Bold** text with `inline_code` and enough words to wrap across "
        "a narrow overlay cleanly.\n" +
        "\n".join(f"- point {i} with **bold** detail and `code_{i}`"
                  for i in range(18))
    )
    monkeypatch.setattr(
        "pedacito.how.ask_how_ephemeral",
        lambda question, cfg=None: {"answer": long_answer})
    session = _headless_session(tmp_path, width=80, height=24)
    try:
        session.handle_line("/how explain settings")
        assert session.how_open is True
        popup = session._how_popup_lines(78, max_rows=10)
        joined = "\n".join(popup)
        assert "Answer heading" in joined
        assert "**" not in joined and "`" not in joined
        assert "more" in joined
        first_top = session.how_scroll
        session.handle_key("PAGE_DOWN")
        assert session.how_scroll > first_top
        frame = session.render_frame(80, 24)
        assert "more" in frame and "**" not in frame
        session.handle_line("/how clear")
        assert session.how_open is False

        session.btw_answer = long_answer
        session.btw_question = "side question"
        session.btw_open = True
        btw_popup = session._btw_popup_lines(78, max_rows=8)
        joined_btw = "\n".join(btw_popup)
        assert "**" not in joined_btw and "more" in joined_btw
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 2. Streaming/sidebar dedupe, echo_stream and tool-card timing
# --------------------------------------------------------------------------- #

def test_live_listener_and_file_tail_dedupe_llm_stream_and_steps(tmp_path):
    session = _headless_session(tmp_path)
    try:
        elog = session.elog
        # Live event carries transport metadata on the JSONL line that the
        # live listener never sees; it must still dedupe with the file tail.
        elog.emit(
            "llm_stream", session_id="ses_test", seq=1,
            phase="content", delta_content="Hello",
            tokens_so_far=1, tok_per_sec=10.0,
        )
        session._poll_events(force=True)
        assert session._live_content == "Hello"
        assert session._stream_status.startswith("[generating...")

        elog.emit(
            "step", session_id="ses_test", seq=2,
            n=1, action="read", detail="alpha.py", obs_chars=10,
        )
        session._poll_events(force=True)
        assert len(session.tool_cards) == 1
        assert session.tool_cards[0]["duration_ms"] == 0

        session._apply_event("tool_call", {
            "name": "read", "id": "call-1", "turn": 1,
            "args": {"file": "beta.py"},
        })
        time.sleep(0.05)
        session._apply_event("tool_result", {
            "id": "call-1", "name": "read", "ok": True,
            "preview": "content",
        })
        cards = [c for c in session.tool_cards if "beta.py" in c["detail"]]
        assert len(cards) == 1
        assert 20 <= cards[0]["duration_ms"] < 2000
    finally:
        session.close()


def test_lazy_real_client_disables_echo_stream_and_cancel_is_reset(tmp_path):
    cfg = _cfg()
    session = TuiSession(tmp_path, cfg, client=None, headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        client = session._ensure_client()
        assert client.echo_stream is False
        assert getattr(client, "_tui_cancelable_http", False) is True
        event = threading.Event()
        client.set_cancel_event(event)
        event.set()
        client.cancel()
        session._cancel_event = event
        session._cancel_notice_emitted = True
        session._finish_task({"result": None, "error": None, "telemetry": {},
                              "done": True, "cancelled": True})
        assert client.cancel_event is None
        assert client._cancel.is_set() is False
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 3. Real PTY: 2D canvas, responsive chrome, overlays
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_pty_80x24_canvas_responsive_and_clean_transcript(tmp_path):
    h = _PtyHarness(tmp_path, rows=24, cols=80, lang="en")
    try:
        assert h.wait_canvas("[CODE]", 5), h.canvas()
        assert h.wait_prompt(5), h.canvas()
        h.session.append(
            "First paragraph with words that should wrap cleanly inside the "
            "transcript.\n\nSecond paragraph.\n```python\nprint('ok')\n```",
            "assistant",
        )
        h.session._redraw(force=True)
        assert h.wait_canvas("First paragraph", 3), h.canvas()
        lines = h.canvas().splitlines()
        assert len(lines) == 24
        assert lines[0].rstrip().endswith("[CODE]")
        assert len(lines[0]) <= 80
        hint_lines = [ln for ln in lines if "/help" in ln and "/quit" in ln]
        assert hint_lines, h.canvas()
        hint = hint_lines[0]
        for token in ("Enter", "S+Tab", "F3", "/help", "/quit"):
            assert token in hint, hint
        # Exact 2D canvas: ◆ appears once, never on blank or fence rows.
        assert sum("\u25c6" in ln for ln in lines[2:-5]) == 1
        assert not any(ln.strip() == "\u25c6" for ln in lines)
        assert not any("```" in ln and "\u25c6" in ln for ln in lines)
    finally:
        h.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_pty_spanish_120x36_header_never_clips_badge_or_hints(tmp_path):
    h = _PtyHarness(tmp_path, rows=36, cols=120, lang="es")
    try:
        assert h.wait_canvas("[C\u00d3DIGO]", 5), h.canvas()
        assert h.wait_prompt(5), h.canvas()
        lines = h.canvas().splitlines()
        assert len(lines) == 36
        assert "[C\u00d3DIGO]" in lines[0]
        assert lines[0].rstrip().endswith("[C\u00d3DIGO]")
        assert not re.search(r"\[C\u00d3DIGO[^]]*$", lines[0].rstrip())
        hints = [ln for ln in lines if "/help" in ln and "/quit" in ln]
        assert hints, h.canvas()
        for token in ("S+Tab", "F3", "/help", "/quit"):
            assert token in hints[0], hints[0]
    finally:
        h.close()


# --------------------------------------------------------------------------- #
# 4. Real PTY: Ctrl-C blocking local call, /a11y on, exact command Enter
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_pty_ctrl_c_cancels_blocking_local_call_and_restores_echo(tmp_path):
    post_seen = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                body = json.dumps(
                    {"data": [{"id": "local-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            if self.path.endswith("/chat/completions"):
                post_seen.set()
                release.wait(15)
                body = json.dumps({
                    "choices": [{"message": {"content": "late reply"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.end_headers()

    server = LocalHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    server_thread = threading.Thread(
        target=server.serve_forever, name="wp9200f-http", daemon=True)
    server_thread.start()

    cfg = _cfg(
        model="local-model",
        provider="local",
        base_url=f"http://127.0.0.1:{port}/v1",
        context_tokens=4096,
    )
    h = _PtyHarness(tmp_path, rows=24, cols=80, cfg=cfg, real_client=True)
    try:
        assert h.wait_canvas("[CODE]", 5), h.canvas()
        h.send_line("/ask hello")
        assert post_seen.wait(6.0), "local server never received the call"
        time.sleep(0.15)
        h.write(b"\x03")                       # Ctrl-C
        deadline = time.monotonic() + 6.0
        returned = False
        while time.monotonic() < deadline:
            lines = h.canvas().splitlines()
            last = lines[-1] if lines else ""
            if (not h.session._task_running and last.startswith("pdc tui (")
                    and "cancelling..." not in last):
                returned = True
                break
            time.sleep(0.05)
        assert returned, h.canvas()
        h.send_line("/quit")
        assert h.wait_exit(6.0), h.raw_text()[-500:]
        assert h.result.get("rc") == 0
        assert h.echo_enabled() is True
    finally:
        release.set()
        h.close()
        server.shutdown()
        server.server_close()
        server_thread.join(2.0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_pty_a11y_toggle_and_exact_command_enter(tmp_path):
    h = _PtyHarness(tmp_path, rows=24, cols=80, lang="en")
    try:
        assert h.wait_canvas("[CODE]", 5), h.canvas()
        assert h.wait_prompt(5), h.canvas()

        # Exact commands whose prefix also matches another command must submit
        # on a single Enter instead of being swallowed by the popup.
        # Generous waits: the Intel macOS CI worker redraws slowly under xdist.
        h.send_line("/think")
        assert h.wait_canvas("Thinking:", 10), h.canvas()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            lines = h.canvas().splitlines()
            if lines and lines[-1].startswith("pdc tui (") and not lines[-1].endswith("> /think"):
                break
            time.sleep(0.02)
        assert not h.canvas().splitlines()[-1].endswith("> /think"), h.canvas()
        assert h.wait_prompt(10), h.canvas()

        h.send_line("/profile")
        assert (h.wait_canvas("Profiles (", 10)
                or h.wait_canvas("No profiles defined", 10)), h.canvas()
        assert h.wait_prompt(10), h.canvas()

        h.send_line("/a11y on")
        assert h.wait_raw("Screen-reader mode on", 10), h.raw_text()[-500:]
        assert h.echo_enabled() is True
        h.send_line("/a11y status")
        assert h.wait_raw("Screen-reader mode is on", 10), h.raw_text()[-500:]
        h.send_line("/a11y off")
        assert h.wait_prompt(10), h.canvas()
        # Wait until the full-screen prompt is actually back before typing.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not h.canvas().splitlines()[-1].startswith("pdc tui ("):
            time.sleep(0.02)
        h.send_line("/status")
        # The /status report now includes the usage evidence block and exceeds
        # a 24-row viewport; assert the visible telemetry section marker.
        assert h.wait_canvas("per-call-site tokens:", 10), h.canvas()
        h.send_line("/quit")
        assert h.wait_exit(6.0), h.raw_text()[-500:]
        assert h.result.get("rc") == 0
        assert h.echo_enabled() is True
    finally:
        h.close()


# --------------------------------------------------------------------------- #
# 5. Real PTY: /rewind restores workspace files via real checkpoint ids
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_pty_rewind_restores_workspace_files(tmp_path, monkeypatch):
    (tmp_path / "beta.py").write_text("BETA = 1\n", encoding="utf-8")
    state = {"n": 1}

    def fake_run_task(root, cfg, client, agent, idx, task, **kwargs):
        pre = checkpoints_mod.ensure_pre_run_checkpoint(
            root, f"baseline before {task}", mode="task")
        state["n"] += 1
        (Path(root) / "beta.py").write_text(
            f"BETA = {state['n']}\n", encoding="utf-8")
        post = checkpoints_mod.create_checkpoint(
            root, f"after {task}", mode="task")
        return loop.TaskResult(
            results=[], reply=f"Changed beta to {state['n']}",
            applied=True, changed=["beta.py"], idx=idx,
            checkpoint_id=str(post["id"]),
            pre_checkpoint_id=str(pre["id"]) if pre else "",
        )

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    cfg = _cfg(unified_chat_default_mode="task")
    # The automatic post-task usage report adds ~30 lines; keep enough rows
    # that the assistant reply and the report are both on screen.
    h = _PtyHarness(tmp_path, rows=100, cols=100, lang="en", cfg=cfg)
    try:
        assert h.wait_prompt(15), h.canvas()
        h.send_line("set beta")
        # The automatic usage report appends below the reply and can scroll
        # the short assistant line out of the 30-row viewport, so check the
        # rendered stream for the reply itself.
        assert h.wait_raw("Changed beta to 2", 60), h.raw_text()[-2000:]
        deadline = time.monotonic() + 60.0
        while h.session._task_running and time.monotonic() < deadline:
            time.sleep(0.02)
        h.send_line("set beta again")
        assert h.wait_raw("Changed beta to 3", 60), h.raw_text()[-2000:]
        deadline = time.monotonic() + 60.0
        while h.session._task_running and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / "beta.py").read_text(encoding="utf-8") == "BETA = 3\n"

        with session_store.SessionStore(tmp_path, read_only=True) as store:
            sess = store.latest_session()
            turns = store.lineage(sess.session_id)
            target = next(
                t for t in turns
                if t.role == "assistant" and "Changed beta to 2" in t.content)
            assert target.checkpoint_id, "TUI assistant turn lacks checkpoint_id"
            turn_id = target.turn_id
        h.send_line(f"/rewind {turn_id}")
        # The PTY redraws each character of the long turn ID on busy CI hosts
        # (especially Intel macOS under xdist).
        assert h.wait_raw("rewound to", 60), h.raw_text()[-2000:]
        assert (tmp_path / "beta.py").read_text(encoding="utf-8") == "BETA = 2\n"
        assert h.wait_raw("restored beta.py", 60), h.raw_text()[-2000:]
        h.send_line("/quit")
        assert h.wait_exit(15.0), h.raw_text()[-500:]
        assert h.result.get("rc") == 0
    finally:
        h.close()
