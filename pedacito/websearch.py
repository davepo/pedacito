"""Pluggable web search for the `web_search` action.

`search_web` runs one of several providers (SearXNG, Brave, Tavily, Exa,
Google, DeepSeek Search, DuckDuckGo), every request SSRF-pinned through
`webfetch._PinnedAdapter` with `trust_env=False` and `allow_redirects=False`,
results filtered through domain allow/deny lists, and numbered with
`citation_id`. When the configured provider is unconfigured or unreachable it
falls back to DuckDuckGo automatically.

`tools.web_search` delegates here but keeps its own permission-broker gating and
the `_web_open` monkeypatch seam: the DDG provider still drives
`tools._web_open`, so existing tests that stand in for the opener keep working.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

from . import security, webfetch

# `tools._web_open` reference captured once at import time, so `_search_ddg`
# can tell the real opener from a monkeypatched stand-in (tests patch
# `tools._web_open`). `tools` is imported here safely: this module is itself
# only ever imported by `tools.web_search`, after `tools` is fully initialised.
from . import tools as _tools  # noqa: E402  (kept below `webfetch` on purpose)

_REAL_WEB_OPEN = _tools._web_open

SEARCH_PROVIDERS = ("searxng", "brave", "tavily", "exa", "google",
                    "deepseek", "ddg")

_DEFAULT_MAX_RESULTS = 5
_TIMEOUT = 12
_USER_AGENT = "pedacito-search/1.0"


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    domain: str
    provider: str
    citation_id: int


class SearchError(RuntimeError):
    """A provider could not run (unconfigured or unreachable)."""


def _api_key(cfg) -> str:
    """The provider API key from the configured environment variable."""
    env = str(getattr(cfg, "web_search_api_key_env", "") or "").strip()
    if env:
        return os.environ.get(env, "")
    return ""


def _pinned_request(method: str, url: str, allowed_hosts=(), *,
                    json_body=None, headers=None, timeout: int = _TIMEOUT):
    """One SSRF-pinned request with `trust_env=False` and
    `allow_redirects=False`. The caller must close the returned response."""
    host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    if not host:
        raise SearchError(f"search endpoint has no hostname: {url!r}")
    named = tuple(a for a in allowed_hosts
                  if str(a).strip().lower().rstrip(".") == host)
    err, ips = security.resolve_checked(host, named)
    if err:
        raise SearchError(err)
    session = webfetch.requests.Session()
    session.trust_env = False
    adapter = webfetch._pinned_adapter_class()(host, ips[0])
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        request_kwargs = {
            "timeout": timeout,
            "allow_redirects": False,
            "headers": {"User-Agent": _USER_AGENT, **(headers or {})},
        }
        if json_body is not None:
            request_kwargs["json"] = json_body
        return session.request(method, url, **request_kwargs)
    finally:
        session.close()


def _read_json(resp) -> dict:
    try:
        body = resp.json()
    except (ValueError, AttributeError):
        raw = resp.text
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {}
    return body if isinstance(body, dict) else {}


def _domain_of(url: str) -> str:
    return (urlparse(url).hostname or "").strip().lower().rstrip(".")


def _filter(results, allow_domains, deny_domains):
    allow = tuple(str(d).strip().lower().rstrip(".")
                  for d in (allow_domains or ()) if str(d).strip())
    deny = tuple(str(d).strip().lower().rstrip(".")
                 for d in (deny_domains or ()) if str(d).strip())
    out = []
    for r in results:
        d = r.domain
        if d and deny and any(d == x or d.endswith("." + x) for x in deny):
            continue
        if d and allow and not any(d == x or d.endswith("." + x)
                                   for x in allow):
            continue
        out.append(r)
    return out


def _cite(results, provider: str, max_results: int):
    """Assign citation ids in order, capping to `max_results`."""
    cited = []
    for i, r in enumerate(results[:max_results], 1):
        cited.append(SearchResult(title=r.title, url=r.url, snippet=r.snippet,
                                  domain=r.domain, provider=provider,
                                  citation_id=i))
    return cited


def _allowed_hosts(cfg) -> tuple[str, ...]:
    return tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())


# ---------------------------------------------------------------- providers

def _search_searxng(cfg, query: str, max_results: int):
    base = str(getattr(cfg, "searxng_url", "") or "").strip().rstrip("/")
    if not base:
        raise SearchError("searxng needs searxng_url")
    url = f"{base}/search?{urlencode({'q': query, 'format': 'json'})}"
    resp = _pinned_request("GET", url, _allowed_hosts(cfg))
    try:
        if resp.status_code >= 400:
            raise SearchError(f"searxng returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    for item in (data.get("results") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        link = str(item.get("url") or "").strip()
        if not link:
            continue
        snippet = str(item.get("content") or "").strip()[:400]
        out.append(SearchResult(title=title, url=link, snippet=snippet,
                                domain=_domain_of(link), provider="searxng",
                                citation_id=0))
    return _cite(out, "searxng", max_results)


def _search_brave(cfg, query: str, max_results: int):
    key = _api_key(cfg)
    if not key:
        raise SearchError("brave needs web_search_api_key_env")
    url = ("https://api.search.brave.com/res/v1/web/search?"
           + urlencode({"q": query, "count": max_results}))
    resp = _pinned_request("GET", url, (),
                           headers={"X-Subscription-Token": key})
    try:
        if resp.status_code >= 400:
            raise SearchError(f"brave returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    web = data.get("web") or {}
    for item in (web.get("results") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        if not link:
            continue
        out.append(SearchResult(
            title=str(item.get("title") or "").strip(), url=link,
            snippet=str(item.get("description") or "").strip()[:400],
            domain=_domain_of(link), provider="brave", citation_id=0))
    return _cite(out, "brave", max_results)


def _search_tavily(cfg, query: str, max_results: int):
    key = _api_key(cfg)
    if not key:
        raise SearchError("tavily needs web_search_api_key_env")
    resp = _pinned_request(
        "POST", "https://api.tavily.com/search", (),
        json_body={"query": query, "max_results": max_results, "api_key": key})
    try:
        if resp.status_code >= 400:
            raise SearchError(f"tavily returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    for item in (data.get("results") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        if not link:
            continue
        out.append(SearchResult(
            title=str(item.get("title") or "").strip(), url=link,
            snippet=str(item.get("content") or "").strip()[:400],
            domain=_domain_of(link), provider="tavily", citation_id=0))
    return _cite(out, "tavily", max_results)


def _search_exa(cfg, query: str, max_results: int):
    key = _api_key(cfg)
    if not key:
        raise SearchError("exa needs web_search_api_key_env")
    resp = _pinned_request(
        "POST", "https://api.exa.ai/search", (),
        json_body={"query": query, "numResults": max_results},
        headers={"x-api-key": key})
    try:
        if resp.status_code >= 400:
            raise SearchError(f"exa returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    for item in (data.get("results") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        if not link:
            continue
        out.append(SearchResult(
            title=str(item.get("title") or "").strip(), url=link,
            snippet=str(item.get("text") or "").strip()[:400],
            domain=_domain_of(link), provider="exa", citation_id=0))
    return _cite(out, "exa", max_results)


def _search_google(cfg, query: str, max_results: int):
    key = _api_key(cfg)
    if not key:
        raise SearchError("google needs web_search_api_key_env")
    parts = key.split()
    api_key = parts[0]
    cx = parts[1] if len(parts) > 1 else ""
    if not cx:
        raise SearchError("google needs a Custom Search Engine id "
                          "(set web_search_api_key_env to 'KEY CX')")
    url = ("https://www.googleapis.com/customsearch/v1?"
           + urlencode({"key": api_key, "cx": cx, "q": query,
                        "num": max_results}))
    resp = _pinned_request("GET", url, ())
    try:
        if resp.status_code >= 400:
            raise SearchError(f"google returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    for item in (data.get("items") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("link") or "").strip()
        if not link:
            continue
        out.append(SearchResult(
            title=str(item.get("title") or "").strip(), url=link,
            snippet=str(item.get("snippet") or "").strip()[:400],
            domain=_domain_of(link), provider="google", citation_id=0))
    return _cite(out, "google", max_results)


def _search_deepseek(cfg, query: str, max_results: int):
    key = _api_key(cfg)
    if not key:
        raise SearchError("deepseek needs web_search_api_key_env")
    resp = _pinned_request(
        "POST", "https://api.deepseek.com/v1/search", (),
        json_body={"query": query, "max_results": max_results},
        headers={"Authorization": f"Bearer {key}"})
    try:
        if resp.status_code >= 400:
            raise SearchError(f"deepseek returned HTTP {resp.status_code}")
        data = _read_json(resp)
    finally:
        resp.close()
    out = []
    for item in (data.get("results") or [])[:max_results]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        if not link:
            continue
        out.append(SearchResult(
            title=str(item.get("title") or "").strip(), url=link,
            snippet=str(item.get("content") or item.get("snippet") or "")
            .strip()[:400],
            domain=_domain_of(link), provider="deepseek", citation_id=0))
    return _cite(out, "deepseek", max_results)


def _search_ddg(cfg, query: str, max_results: int):
    """DuckDuckGo HTML scrape, SSRF-pinned through `_pinned_request` with
    `allow_redirects=False` and `allow_hosts=()` -- the same SSRF + no-redirect
    contract as the other six providers. A monkeypatched `tools._web_open`
    (tests) keeps the legacy opener seam."""
    from urllib.parse import quote

    url = _tools._WEB_SEARCH_ENGINE + quote(query)
    if _tools._web_open is not _REAL_WEB_OPEN:
        # A test stands in for the opener: drive the legacy monkeypatch seam.
        resp = _tools._web_open(url, _allowed_hosts(cfg))
        try:
            status = int(getattr(resp, "status", 200) or 200)
            body = _tools._web_body(resp)
        finally:
            try:
                resp.close()
            except Exception:
                pass
    else:
        # Real opener: enforce the exact same SSRF + no-redirect contract as
        # every other provider.
        resp = _pinned_request("GET", url, ())
        try:
            status = resp.status_code
            body = resp.text
        finally:
            resp.close()
    if status >= 400:
        raise SearchError(f"ddg returned HTTP {status}")
    out = []
    for title, link, snippet in _tools._ddg_results(body)[:max_results]:
        out.append(SearchResult(title=title, url=link, snippet=snippet,
                                domain=_domain_of(link), provider="ddg",
                                citation_id=0))
    return _cite(out, "ddg", max_results)


_PROVIDERS = {
    "searxng": _search_searxng,
    "brave": _search_brave,
    "tavily": _search_tavily,
    "exa": _search_exa,
    "google": _search_google,
    "deepseek": _search_deepseek,
    "ddg": _search_ddg,
}


def _choose_provider(cfg, provider) -> str:
    """The provider to try first, falling back to `ddg` when unconfigured."""
    if provider:
        return str(provider).strip().lower()
    name = str(getattr(cfg, "web_search_provider", "") or "").strip().lower()
    if name not in SEARCH_PROVIDERS:
        name = "searxng"
    if name == "searxng":
        return "searxng" if str(getattr(cfg, "searxng_url", "") or "").strip() \
            else "ddg"
    if name != "ddg" and not _api_key(cfg):
        return "ddg"
    return name


def search_web(
    cfg,
    query: str,
    *,
    provider: str | None = None,
    max_results: int = 5,
    allow_domains: tuple[str, ...] = (),
    deny_domains: tuple[str, ...] = (),
) -> tuple[list[SearchResult], str]:
    """Run pluggable web search with SSRF pinning, domain allow/deny filtering,
    and automatic DuckDuckGo fallback when the primary provider is unconfigured
    or unreachable. Returns ``(results, provider_used_or_error)``."""
    q = " ".join(str(query or "").split())
    if not q:
        return [], "error: web_search needs a query"
    n = max(1, min(int(max_results or _DEFAULT_MAX_RESULTS), 20))

    cfg_allow = tuple(getattr(cfg, "web_search_allow_domains", ()) or ())
    cfg_deny = tuple(getattr(cfg, "web_search_deny_domains", ()) or ())
    allow = tuple(cfg_allow) + tuple(allow_domains or ())
    deny = tuple(cfg_deny) + tuple(deny_domains or ())

    primary = _choose_provider(cfg, provider)
    order = [primary] if primary == "ddg" else [primary, "ddg"]
    last_err = ""
    for name in order:
        # Resolve dynamically so tests (and future provider swaps) can monkeypatch
        # the per-provider function through the module namespace.
        fn = globals().get(f"_search_{name}") or _PROVIDERS.get(name)
        if fn is None:
            continue
        try:
            results = fn(cfg, q, n)
        except SearchError as exc:
            last_err = f"{name}: {exc}"
            continue
        except Exception as exc:                 # never raise out of search
            last_err = f"{name}: {type(exc).__name__}: {exc}"
            continue
        filtered = _filter(results, allow, deny)
        if filtered or name == "ddg":
            return filtered, name
        last_err = f"{name}: no results after domain filtering"
    return [], last_err or "error: no provider available"
