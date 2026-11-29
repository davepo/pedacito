"""`webfetch.tool_fetch`: SSRF refusal, redaction framing, and taint wiring."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import session_ctx, webfetch
from pedacito.config import Config
from pedacito.index import Index


class _FakeResp:
    def __init__(self, text, status=200):
        self._chunks = [text.encode()]
        self.status_code = status
        self.headers = {"Content-Type": "text/plain; charset=utf-8"}
        self.url = "https://example.com/page"

    def iter_content(self, n):
        yield from self._chunks

    def close(self):
        pass


def test_tool_fetch_requires_allow_fetch(tmp_path):
    cfg = Config()
    cfg.allow_fetch = False
    out = webfetch.tool_fetch(Index(tmp_path, []), cfg, "https://example.com/x")
    assert out.startswith("ERROR")


def test_tool_fetch_refuses_private_host_without_name(tmp_path):
    cfg = Config()
    cfg.allow_fetch = True
    cfg.fetch_allowed_hosts = ()
    out = webfetch.tool_fetch(Index(tmp_path, []), cfg,
                              "http://169.254.169.254/meta-data")
    assert out.startswith("ERROR")


def test_tool_fetch_marks_session_tainted(tmp_path, monkeypatch):
    resp = _FakeResp("<html><body>external text</body></html>")
    monkeypatch.setattr(webfetch, "_pinned_get", lambda *a, **k: resp)
    cfg = Config()
    cfg.allow_fetch = True
    cfg.fetch_allowed_hosts = ("example.com",)
    ctx = session_ctx.SessionContext(cfg=cfg)
    with session_ctx.use_session(ctx):
        out = webfetch.tool_fetch(Index(tmp_path, []), cfg,
                                  "https://example.com/page")
        assert "EXTERNAL CONTENT" in out
        tracker = ctx.taint
        assert tracker is not None and tracker.tainted_sources
        assert any(s["kind"] == "fetch" for s in tracker.tainted_sources)
