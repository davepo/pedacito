"""Pluggable web search providers: parsing, domain filtering, citations and
the automatic DuckDuckGo fallback (all offline, HTTP layer monkeypatched)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import websearch
from pedacito.config import Config


class _FakeResp:
    def __init__(self, body=None, status=200, text=""):
        self._body = body if body is not None else {}
        self._text = text
        self.status_code = status
        self.closed = False

    def json(self):
        if isinstance(self._body, dict):
            return self._body
        raise ValueError("not json")

    @property
    def text(self):
        return self._text

    def close(self):
        self.closed = True


def _cfg(**kw):
    cfg = Config()
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# ------------------------------------------------------------ provider choice

def test_choose_provider_defaults_and_fallbacks():
    assert websearch._choose_provider(_cfg(), None) == "ddg"          # no url/key
    assert websearch._choose_provider(_cfg(searxng_url="http://x:8888"),
                                      None) == "searxng"
    assert websearch._choose_provider(_cfg(web_search_provider="brave"),
                                      None) == "ddg"                  # no key
    monkey = pytest.MonkeyPatch()
    monkey.setenv("B_KEY", "k")
    try:
        assert websearch._choose_provider(
            _cfg(web_search_provider="brave",
                 web_search_api_key_env="B_KEY"), None) == "brave"
    finally:
        monkey.undo()


def test_filter_applies_allow_and_deny():
    r = [websearch.SearchResult("t", "https://docs.python.org/x", "s",
                                "docs.python.org", "ddg", 1),
         websearch.SearchResult("t", "https://example.com/x", "s",
                                "example.com", "ddg", 2)]
    out = websearch._filter(r, ("docs.python.org",), ())
    assert [x.domain for x in out] == ["docs.python.org"]
    out = websearch._filter(r, (), ("example.com",))
    assert [x.domain for x in out] == ["docs.python.org"]


def test_citations_are_numbered():
    r = [websearch.SearchResult("t", "https://a", "s", "a", "ddg", 0),
         websearch.SearchResult("t", "https://b", "s", "b", "ddg", 0)]
    out = websearch._cite(r, "ddg", 2)
    assert [x.citation_id for x in out] == [1, 2]


# ------------------------------------------------------------- provider parse

def test_searxng_parse(monkeypatch):
    resp = _FakeResp({"results": [
        {"title": "T", "url": "https://docs.python.org/3/", "content": "snippet"},
    ]})
    monkeypatch.setattr(websearch, "_pinned_request",
                        lambda *a, **k: resp)
    cfg = _cfg(searxng_url="http://127.0.0.1:8888",
               fetch_allowed_hosts=("127.0.0.1",))
    out = websearch._search_searxng(cfg, "python", 5)
    assert out[0].title == "T" and out[0].url.endswith("/3/")
    assert out[0].citation_id == 1


def test_brave_parse(monkeypatch):
    resp = _FakeResp({"web": {"results": [
        {"title": "B", "url": "https://example.org/b", "description": "desc"},
    ]}})
    monkeypatch.setattr(websearch, "_pinned_request", lambda *a, **k: resp)
    monkeypatch.setenv("BRAVE_KEY", "k")
    cfg = _cfg(web_search_api_key_env="BRAVE_KEY")
    out = websearch._search_brave(cfg, "q", 5)
    assert out[0].provider == "brave" and out[0].url == "https://example.org/b"


def test_tavily_parse(monkeypatch):
    resp = _FakeResp({"results": [
        {"title": "T", "url": "https://example.org/t", "content": "c"},
    ]})
    monkeypatch.setattr(websearch, "_pinned_request", lambda *a, **k: resp)
    monkeypatch.setenv("TAVILY_KEY", "k")
    cfg = _cfg(web_search_api_key_env="TAVILY_KEY")
    out = websearch._search_tavily(cfg, "q", 5)
    assert out[0].provider == "tavily"


def test_unconfigured_provider_raises_search_error():
    with pytest.raises(websearch.SearchError):
        websearch._search_brave(_cfg(), "q", 5)


def test_searxng_requires_url():
    with pytest.raises(websearch.SearchError):
        websearch._search_searxng(_cfg(), "q", 5)


# ------------------------------------------------------------- search_web glue

def test_search_web_delegates_and_returns_provider(monkeypatch):
    results = [websearch.SearchResult("t", "https://a", "s", "a", "searxng", 1)]
    monkeypatch.setattr(websearch, "_search_searxng", lambda cfg, q, n: results)
    monkeypatch.setattr(websearch, "_search_ddg", lambda cfg, q, n: [])
    cfg = _cfg(searxng_url="http://127.0.0.1:8888",
               fetch_allowed_hosts=("127.0.0.1",))
    out, provider = websearch.search_web(cfg, "hello")
    assert provider == "searxng" and out == results


def test_search_web_falls_back_to_ddg_on_error(monkeypatch):
    def boom(cfg, q, n):
        raise websearch.SearchError("down")

    ddg = [websearch.SearchResult("d", "https://d", "s", "d", "ddg", 1)]
    monkeypatch.setattr(websearch, "_search_searxng", boom)
    monkeypatch.setattr(websearch, "_search_ddg", lambda cfg, q, n: ddg)
    cfg = _cfg(searxng_url="http://127.0.0.1:8888",
               fetch_allowed_hosts=("127.0.0.1",))
    out, provider = websearch.search_web(cfg, "hello")
    assert provider == "ddg" and out == ddg


def test_search_web_empty_query():
    out, err = websearch.search_web(Config(), "   ")
    assert out == [] and "query" in err
