"""R10-F02 (P2): client-side stall detection against a stalled backend.

The server-side Lemonade 2026.51.5 unload/residency behavior is NOT fixed
here and is not claimed to be. These tests cover the product-side mitigation:
the client aborts a stalled/crawling loopback backend within its configured
bounds, does not replay POSTs into it, and honours cancellation while a
blocked stream read is parked.
"""
from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMClient, LLMError, RunCancelledError  # noqa: E402


class _StalledBackend:
    """Loopback server that hangs after SSE headers (or trickles tokens)."""

    def __init__(self, mode: str):
        self.mode = mode
        self.posts = 0
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(
                target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(1.0)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            self.posts += 1
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n")
            if self.mode == "hang":
                # Headers arrived, but the model never produces a token.
                self._stop.wait(5.0)
                return
            if self.mode == "trickle":
                frame = (b'data: {"choices":[{"delta":{"content":"x"},'
                         b'"finish_reason":null}]}\n\n')
                chunk = (f"{len(frame):x}\r\n".encode("ascii") + frame
                         + b"\r\n")
                for _ in range(200):
                    if self._stop.wait(0.03):
                        return
                    conn.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _cfg(port: int, **overrides) -> Config:
    cfg = Config()
    cfg.base_url = f"http://127.0.0.1:{port}/v1"
    cfg.model = "stalled-local-model"
    cfg.circuit_breaker = False
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


@pytest.mark.parametrize("action", ["close", "shutdown", "response"])
def test_windows_http_socket_read_ownership(monkeypatch, action):
    import select
    from urllib3.connectionpool import HTTPConnectionPool
    from pedacito.llm import routing

    monkeypatch.setattr(routing, "_WINDOWS_HTTP", True)
    adapter = routing._tracked_classes()[0](lambda *_: None)
    pool = adapter.poolmanager.connection_from_url("http://127.0.0.1/")
    left, right = socket.socketpair()
    with left, right:
        monkeypatch.setattr(HTTPConnectionPool.ConnectionCls, "_new_conn", lambda self: left)
        with pool.ConnectionCls("127.0.0.1")._new_conn() as sock:
            if action == "response":
                with sock.makefile("rb") as reader:
                    sock.close()
                    right.sendall(b"ok")
                    assert reader.read(2) == b"ok"
                return

            def interrupt(*args):
                if action == "close":
                    sock.close()
                    raise ValueError("negative descriptor")
                sock.shutdown(socket.SHUT_RDWR)
                return [sock], [], []

            monkeypatch.setattr(select, "select", interrupt)
            with pytest.raises(ConnectionAbortedError):
                sock.recv_into(bytearray(1))


@pytest.mark.parametrize("windows_poll", [True] if sys.platform == "win32" else [False, True])
def test_client_aborts_stalled_backend_without_runaway_posts(monkeypatch, windows_poll):
    from pedacito.llm import routing
    monkeypatch.setattr(routing, "_WINDOWS_HTTP", windows_poll)
    # 1) Stalled after headers: no token progress -> progress_timeout aborts
    #    promptly and the POST is never retried into the wedged backend.
    backend = _StalledBackend("hang")
    try:
        cfg = _cfg(backend.port, timeout=5.0, progress_timeout=0.35)
        client = LLMClient(cfg)
        started = time.monotonic()
        with pytest.raises(LLMError) as exc:
            client.chat([{"role": "user", "content": "hi"}], 10, stream=True)
        elapsed = time.monotonic() - started
        assert elapsed < 2.0, elapsed
        assert backend.posts == 1
        assert "stalled" in str(exc.value).lower()
        assert "progress_timeout" in str(exc.value)
        assert getattr(exc.value, "retryable", None) is False
        assert getattr(exc.value, "non_replayable", False) is True
    finally:
        backend.close()

    # 2) Crawling stream: tokens keep arriving slowly, so the hard per-request
    #    timeout (not just idle silence) closes the loop boundedly.
    backend = _StalledBackend("trickle")
    try:
        cfg = _cfg(backend.port, timeout=0.5, progress_timeout=10.0)
        client = LLMClient(cfg)
        started = time.monotonic()
        with pytest.raises(LLMError) as exc:
            client.chat([{"role": "user", "content": "hi"}], 10, stream=True)
        elapsed = time.monotonic() - started
        assert elapsed < 2.5, elapsed
        assert backend.posts == 1
        assert getattr(exc.value, "retryable", None) is False
        assert "did not answer within" in str(exc.value)
    finally:
        backend.close()

    # 3) Cancellation reaches a request blocked waiting for stream data.
    backend = _StalledBackend("hang")
    try:
        cfg = _cfg(backend.port, timeout=10.0, progress_timeout=10.0)
        client = LLMClient(cfg)
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(RunCancelledError):
                client.chat([{"role": "user", "content": "hi"}], 10,
                            stream=True, cancel_event=cancel)
        finally:
            timer.cancel()
        assert time.monotonic() - started < 2.0
        assert backend.posts == 1
    finally:
        backend.close()
