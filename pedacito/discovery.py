"""Model-server discovery.

`discover_servers` finds local model servers by probing candidate URLs, then
labels each one by what it answers (its fingerprint), not by the port it
listens on. Ports are user-configurable and collide: Lemonade may listen on
11434, the port that used to mean "Ollama", and LM Studio on 1234, so the old
fixed port -> label table is gone. A server is identified by its replies:

    Lemonade        `owned_by: "lemonade"`, or a `/api/v1/health` endpoint
    LM Studio       a native `/api/v0/models` endpoint (or a `/api/v1/models`
                    listing when nothing else answers)
    Ollama          `/api/version` plus `/api/tags`
    llama.cpp       a `/props` endpoint
    anything else   "OpenAI-compatible"

Candidates, in order:

    1. explicit URLs (e.g. from `--url`);
    2. the base_url of every existing profile, which re-finds custom ports;
    3. `ports` (default `DEFAULT_PORTS`), each tried on localhost;
    4. the `PEDACITO_DISCOVERY_URLS` environment variable.

Each candidate is tried with both `/v1` and `/api/v1` prefixes, so a server
that serves only one of them still shows up.

LAN consent (WP-9502): probing a private/LAN endpoint from an ad-hoc URL or
host list requires explicit consent (`lan_consent=True`). Existing profile
URLs are already explicit configuration and stay probeable. With consent,
this pass also tries the local machine's LAN addresses and any `lan_hosts`
(or `PEDACITO_LAN_HOSTS`) on the default ports; without it those candidates
are reported as `lan-consent-required` in `scan_servers` and never contacted.

`scan_servers` is the explainable variant (WP-9317 P1 slice 17B): the same
probes, but every candidate carries its evidence (which endpoints answered,
the fingerprint label, the listed models), and candidates that did not answer
are reported too (`unreachable` / `no-answer`), so a doctor report can
explain an empty scan and guide offline recovery.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import time
from urllib.parse import urlparse

from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")

# The well-known local ports, probed on localhost when nothing else points at a
# server. They are hints, not identities: the fingerprint below decides the
# label, so two servers may share a host and any port works.
DEFAULT_PORTS = (1234, 11434, 8000, 8080)

# Name fragments that mark an embedding model. The scan drops these: they
# cannot run the harness. Checked against the `id`/`name`/`model` field.
_EMBEDDING_NAME_MARKERS = (
    "embed", "bge-", "e5-", "gte-", "minilm", "nomic-embed", "all-mpnet",
)

_GIB = 1024 ** 3

# Onboarding payload labels (stable contract for CLI/GUI/TUI consumers).
INSTALLED_LOCALLY_LABEL = "Already installed locally"
FIT_LABELS = {
    "fits": "Fits VRAM",
    "tight": "Tight",
    "too_large": "Too large for VRAM",
    "unknown": "Fit unknown",
}


_LOCALHOST_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*://)localhost(?=/|:|$)",
                           re.IGNORECASE)
_AUTHORITY_RE = re.compile(r"\A([a-zA-Z][a-zA-Z0-9+.\-]*://[^/]*)(.*)\Z")


def normalize_url(url) -> str:
    """The canonical form of a server URL for comparing candidates.

    One server is often spelled several ways (a profile's
    `http://localhost:11434/v1/` vs a scan's `http://127.0.0.1:11434`), and
    probing both spellings makes the same server show up twice. This folds
    those spellings into one key: trailing slashes dropped, the `localhost`
    host written as `127.0.0.1`, and a `/v1` (or `/api/v1`) suffix removed so
    the same endpoint is never probed -- or listed -- twice."""
    u = str(url or "").strip().rstrip("/")
    u = _LOCALHOST_RE.sub(r"\g<1>127.0.0.1", u, count=1)
    # scheme and host are case-insensitive; the path is not, so lower only the
    # `scheme://authority` part ("HTTP://LocalHost:9/" == "http://127.0.0.1:9")
    m = _AUTHORITY_RE.match(u)
    if m:
        u = m.group(1).lower() + m.group(2)
    for suffix in ("/api/v1", "/v1"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
            break
    return u


def _root(base_url: str) -> str:
    """Strip a `/v1` or `/api/v1` suffix, leaving the server root where the
    native endpoints (`/api/v0/models`, `/api/tags`, ...) live."""
    base = (base_url or "").rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _slice(timeout: float, deadline) -> float:
    """The per-request timeout, capped by the time left in the scan budget.
    `deadline` is a monotonic timestamp (None = no budget). A spent budget
    answers 0 so the caller skips the request entirely."""
    if deadline is None:
        return timeout
    return max(0.0, min(timeout, deadline - time.monotonic()))


def _get(url: str, timeout: float, headers=None, deadline=None):
    """A 200 response from `url`, or None on any failure (wrong status, JSON
    error, timeout, refusal). Every probe is best-effort. With a `deadline`,
    the request is bounded by the remaining scan budget and skipped once the
    budget is spent."""
    timeout = _slice(timeout, deadline)
    if timeout <= 0:
        return None
    try:
        r = requests.get(url, headers=headers, timeout=timeout)
    except Exception:
        return None
    return r if r.status_code == 200 else None


def _data(resp) -> dict | list | None:
    try:
        return resp.json()
    except Exception:
        return None


def _auth_headers(root: str, auth) -> dict:
    """The Authorization (or other) headers for one candidate root.

    `auth` is a mapping of server URL -> header dict, one entry per configured
    profile. Keys are normalized before comparing, so `localhost` and
    `127.0.0.1` spellings (and a `/v1` suffix) still match. A callable is
    accepted too, for callers that resolve credentials themselves.
    """
    if not auth:
        return {}
    if callable(auth):
        return dict(auth(root) or {})
    want = normalize_url(root)
    for url, headers in auth.items():
        if normalize_url(url) == want:
            return dict(headers or {})
    return {}


def _entries_from(data) -> list[dict] | None:
    """The model-entry list from an OpenAI-shape (`data`) or Ollama-shape
    (`models`) payload, or None when the payload carries no list."""
    if isinstance(data, dict):
        entries = data.get("data") or data.get("models") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    entries = [m for m in entries if isinstance(m, dict)]
    return entries or None


def _list_entries(url: str, timeout: float, headers=None, deadline=None,
                  evidence: dict | None = None, path: str = "") -> list[dict] | None:
    resp = _get(url, timeout, headers, deadline)
    if evidence is not None and path:
        evidence[path] = resp is not None
    return _entries_from(_data(resp)) if resp else None


def _model_id(entry: dict) -> str | None:
    for key in ("id", "name", "model"):
        value = entry.get(key)
        if value:
            return str(value)
    return None


def _is_lemonade(entries: list[dict]) -> bool:
    return any(str(m.get("owned_by", "")).lower() == "lemonade" for m in entries)


def _strata_health(root: str, timeout: float, headers=None, deadline=None,
                   evidence: dict | None = None) -> dict | None:
    """The public `/health` body when `root` is a Strata/Avalon server.

    Both answer `/health` without credentials and name their service:
    `{"service": "strata", "model": ..., "max_context": ..., "loaded": ...}`.
    Other OpenAI-compatible servers may also answer `/health` with a generic
    `{"status": "ok"}`; only the `service` marker identifies these two.

    `evidence` (WP-9317 P1 slice 17B), when a dict, records whether the
    endpoint answered, so a scan can explain the fingerprint it assigned.
    """
    resp = _get(root + "/health", timeout, headers, deadline)
    if evidence is not None:
        evidence["/health"] = resp is not None
    data = _data(resp) if resp else None
    if isinstance(data, dict) and str(data.get("service") or "").lower() in (
            "strata", "avalon"):
        return data
    return None


def _strata_entries(root: str, timeout: float, headers=None, deadline=None,
                    evidence: dict | None = None) -> list[dict] | None:
    """The model listing from Strata/Avalon's public `/health`.

    Their OpenAI listing (`/v1/models`) requires the configured API key, but
    `/health` names the one resident model and its context window without
    credentials. That is enough for discovery to report the server and model
    even before a profile carrying its key exists; `describe_models` keeps the
    `max_context` value the listing could not fetch.
    """
    data = _strata_health(root, timeout, headers, deadline, evidence=evidence)
    mid = data.get("model") if data else None
    if not mid:
        return None
    entry: dict = {"id": str(mid)}
    ctx = data.get("max_context") or data.get("context_length")
    try:
        if ctx:
            entry["context_length"] = int(ctx)
    except (TypeError, ValueError):
        pass
    if "loaded" in data:
        entry["loaded"] = bool(data["loaded"])
    # Strata/Avalon's public /health also states whether an API key is needed
    # and which runtime serves it. Both ride the entry so describe_models can
    # surface them -- a key-protected /v1/models that answered 401 still
    # reports its provider and auth requirement.
    entry["requires_api_key"] = bool(data.get("api_key"))
    entry["provider"] = str(data.get("service") or "strata").lower()
    return [entry]


def _fingerprint(root: str, timeout: float, headers=None, deadline=None,
                 evidence: dict | None = None) -> str:
    """Label a server at `root` from its native endpoints; "" when none of the
    server-specific endpoints answer (a bare OpenAI-compatible server).

    `evidence` (WP-9317 P1 slice 17B), when a dict, records every probed
    endpoint as `path -> answered (bool)`, so a scan can explain WHY a server
    got its label instead of just what it got."""
    def hit(path: str):
        resp = _get(root + path, timeout, headers, deadline)
        if evidence is not None:
            evidence[path] = resp is not None
        return resp

    # Strata/Avalon name their service on the public /health endpoint; this
    # works even when /v1/models is behind an API key (a 401 probe).
    strata = _strata_health(root, timeout, headers, deadline, evidence=evidence)
    if strata:
        return str(strata["service"]).title()
    # Lemonade owns /api/v1/health, so it wins even on a port another server
    # historically used (e.g. Lemonade on 11434 must not read "Ollama").
    if hit("/api/v1/health"):
        return "Lemonade"
    if hit("/api/v0/models"):
        return "LM Studio"
    if hit("/api/version") and hit("/api/tags"):
        return "Ollama"
    if hit("/props"):
        return "llama.cpp"
    # Other registry-local runtimes with a cheap public identity endpoint.
    # These checks run only after the long-standing ones, so existing labels
    # keep their exact spelling.
    if hit("/get_model_info"):
        return "SGLang"
    if hit("/api/v1/info"):
        return "KoboldCpp"
    if hit("/v1/model"):
        return "TabbyAPI"
    return ""


def runtime_preset_id(label: str) -> str:
    """The provider-registry id for a discovery label ("" when unknown).

    Keeps the human label ("LM Studio", "llama.cpp", ...) used by older scan
    output while giving new surfaces one stable ASCII id to reference.
    """
    from . import providers
    runtime = providers.local_runtime_for_label(label)
    return runtime.id if runtime is not None else ""


def _ollama_entries(root: str, timeout: float, headers=None, deadline=None,
                    evidence: dict | None = None) -> list[dict] | None:
    """Ollama's native listing (`/api/tags`) spells models as `name`."""
    resp = _get(root + "/api/tags", timeout, headers, deadline)
    if evidence is not None:
        evidence["/api/tags"] = resp is not None
    data = _data(resp) if resp else None
    models = (data or {}).get("models") if isinstance(data, dict) else None
    if not models:
        return None
    return [{"id": m.get("name")} for m in models
            if isinstance(m, dict) and m.get("name")]


_LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "::1"))


def _listening(root: str, timeout: float, deadline=None) -> bool:
    """Whether a loopback server root accepts a TCP connection quickly.

    Without this, a dead local port costs five or six HTTP timeouts (one per
    fingerprint endpoint) before the probe gives up. On Windows a closed
    local port can absorb the whole timeout, so a scan of the four default
    ports exceeded the GUI request's budget. Remote candidates are left to
    HTTP's own timeout: a hosted URL may be slow to connect and is not part
    of the local-port scan."""
    try:
        parsed = urlparse(root)
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if not host:
        return False
    if host not in _LOCAL_HOSTS:
        return True
    limit = min(0.75, _slice(timeout, deadline))
    if limit <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=limit):
            return True
    except OSError:
        return False


def _probe_root(root: str, timeout: float, headers=None, deadline=None,
                evidence: dict | None = None):
    """Identify and list one server at `root`. Returns (label, base_url,
    [model ids]) or None when the root answers nothing. `evidence` (a dict,
    WP-9317 P1 slice 17B) records every probed endpoint as
    `path -> answered`, so a scan can explain the result it reports."""
    if not _listening(root, timeout, deadline):
        return None
    label = _fingerprint(root, timeout, headers, deadline, evidence=evidence)
    v1 = _list_entries(root + "/v1/models", timeout, headers, deadline,
                       evidence, "/v1/models")
    api = _list_entries(root + "/api/v1/models", timeout, headers, deadline,
                        evidence, "/api/v1/models")
    entries = v1 if v1 is not None else api
    base_url = (root + "/v1") if v1 is not None else \
               (root + "/api/v1") if api is not None else ""

    # Native listings when the OpenAI shim is absent.
    if entries is None:
        if label == "Ollama":
            entries = _ollama_entries(root, timeout, headers, deadline,
                                      evidence)
            base_url = root + "/v1"
        elif label == "LM Studio":
            entries = _list_entries(root + "/api/v0/models", timeout, headers,
                                    deadline, evidence, "/api/v0/models")
            base_url = root + "/v1"
        elif label in ("Strata", "Avalon"):
            # The key-protected /v1/models answered 401; /health still names
            # the resident model, so the server is discoverable before its
            # key is imported.
            entries = _strata_entries(root, timeout, headers, deadline,
                                      evidence)
            base_url = root + "/v1"

    if entries is None and label == "":
        return None

    if entries is not None:
        if _is_lemonade(entries) and label in ("", "LM Studio"):
            # Lemonade also answers LM Studio's native /api/v0/models; if its
            # own /api/v1/health probe was missed, the listing still names it.
            label = "Lemonade"
        elif label == "" and v1 is None and api is not None:
            # Only a native /api/v1 surface answered: LM Studio's layout,
            # once Lemonade (which also serves /api/v1) is ruled out.
            label = "LM Studio"

    ids = [mid for m in (entries or []) if (mid := _model_id(m))]
    return (label or "OpenAI-compatible", base_url or (root + "/v1"), ids)


_LAN_V4_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    "169.254.0.0/16"))
_LAN_V6_NETS = (ipaddress.ip_network("fc00::/7"),
                ipaddress.ip_network("fe80::/10"))
_LAN_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".ts.net")


def url_scope(url: str) -> str:
    """Classify a model-server URL as ``loopback``, ``lan`` or ``public``.

    A private LAN address (RFC 1918, CGNAT/Tailscale 100.64/10, IPv6 ULA or
    link-local, or a local mDNS/dot-local name) is ``lan``: reaching it is
    subject to explicit LAN consent. Loopback is always local; everything
    else is an explicitly addressed remote/hosted endpoint."""
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        host = ""
    host = host.strip("[]").partition("%")[0]
    if not host:
        return "loopback"
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") \
            or host.endswith(".localhost"):
        return "loopback"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.is_loopback:
            return "loopback"
        nets = _LAN_V4_NETS if addr.version == 4 else _LAN_V6_NETS
        if addr.is_link_local or any(addr in net for net in nets):
            return "lan"
        return "public"
    if host.endswith(_LAN_SUFFIXES):
        return "lan"
    return "public"


def is_lan_url(url: str) -> bool:
    """True when `url` targets a private-LAN (non-loopback) endpoint."""
    return url_scope(url) == "lan"


def local_lan_addresses() -> list[str]:
    """Best-effort, offline-safe LAN addresses of this machine.

    Used only after explicit LAN consent. Resolves the hostname through the
    OS resolver (no external traffic); a failure yields an empty list."""
    out: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            addr = str(info[4][0] or "")
            if addr and url_scope("http://" + addr) == "lan" \
                    and addr not in out:
                out.append(addr)
    except OSError:
        pass
    return sorted(out)


def _lan_host_list(lan_hosts=()) -> list[str]:
    hosts: list[str] = []
    for raw in list(lan_hosts or ()) + \
            os.environ.get("PEDACITO_LAN_HOSTS", "").split():
        host = str(raw or "").strip()
        if not host:
            continue
        if "://" in host:
            try:
                host = (urlparse(host).hostname or "").strip()
            except ValueError:
                continue
        host = host.strip("[]")
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _candidate_plan(urls, profile_urls, ports, *, lan_consent: bool = False,
                    lan_hosts=(), lan_urls=(),
                    include_env: bool = True) -> tuple[list[str], list[str],
                                                       list[str]]:
    """(roots to probe, LAN roots skipped without consent, consented LAN roots)."""
    roots: list[str] = []
    skipped_lan: list[str] = []
    scanned_lan: list[str] = []

    def add(url: str, *, source: str = "") -> None:
        root = normalize_url(url)
        if not root or root in roots or root in skipped_lan:
            return
        scope = url_scope(url)
        if scope == "lan" and source != "profile" and not lan_consent:
            skipped_lan.append(root)
            return
        roots.append(root)
        if scope == "lan":
            scanned_lan.append(root)

    for url in urls:
        add(url)
    for url in profile_urls:
        add(url, source="profile")
    for port in ports:
        add(f"http://localhost:{port}")
    if include_env:
        for url in os.environ.get("PEDACITO_DISCOVERY_URLS", "").split():
            add(url)
    for url in lan_urls:
        add(url)
    if lan_consent:
        hosts = _lan_host_list(lan_hosts)
        for host in local_lan_addresses():
            if host not in hosts:
                hosts.append(host)
        for host in hosts:
            bare = host.strip("[]")
            if ":" in bare and not bare.startswith("["):
                bare = f"[{bare}]"
            for port in ports:
                add(f"http://{bare}:{port}")
    return roots, skipped_lan, scanned_lan


def _candidate_roots(urls, profile_urls, ports, *, lan_consent: bool = False,
                     lan_hosts=(), lan_urls=(),
                     include_env: bool = True) -> list[str]:
    """The deduplicated server roots to probe, in the documented order.

    Every candidate goes through `normalize_url` first, so `localhost` and
    `127.0.0.1` spellings (and trailing slashes or `/v1` suffixes) of one
    server collapse into a single root that is probed exactly once. Ad-hoc LAN
    URLs/hosts are skipped unless `lan_consent=True`; existing profile URLs are
    explicit configuration and always probed. `include_env=False` ignores
    `PEDACITO_DISCOVERY_URLS` for strictly loopback-only callers."""
    roots, _skipped, _scanned = _candidate_plan(
        urls, profile_urls, ports, lan_consent=lan_consent,
        lan_hosts=lan_hosts, lan_urls=lan_urls, include_env=include_env)
    return roots


def discover_servers(timeout: float = 2.0, urls=(), ports=None,
                     profile_urls=(), headers=None, budget=None,
                     deadline=None, auth=None, lan_consent: bool = False,
                     lan_hosts=(), lan_urls=(),
                     include_env: bool = True) -> list[tuple[str, str, list[str]]]:
    """Probe candidates for local model servers.

    Returns `[(label, base_url, [model ids])]` for each server that answers,
    deduplicated by normalized server root (`normalize_url`). `ports=None`
    means the well-known local ports; pass `ports=()` to probe only the
    explicit `urls` / `profile_urls`.

    `budget` (seconds) caps the WHOLE discovery pass on a monotonic deadline:
    each probe is bounded by the time left, and once the budget is spent the
    loop stops and returns the servers found so far (partial results beat a
    GUI request that hangs on a slow remote URL). `deadline`, when given, is
    an already-computed monotonic timestamp shared with a caller's wider
    budget (it wins over `budget`).

    `headers` applies to every candidate (one explicit URL, one key).
    `auth` is a mapping of server URL -> header dict for per-server
    credentials: a configured profile's own key is sent only to that profile's
    endpoint, so a scan can list an API-key-protected local server (Strata)
    without leaking one server's key to another. Merge order is `headers`
    first, then `auth` for the matching root.

    `lan_consent=True` explicitly allows probing private-LAN URLs, `lan_urls`,
    `lan_hosts` (and `PEDACITO_LAN_HOSTS`) plus this machine's LAN addresses;
    without it ad-hoc LAN candidates are not contacted."""
    if deadline is None and budget is not None:
        deadline = time.monotonic() + max(0.0, float(budget))
    roots = _candidate_roots(urls, profile_urls,
                             DEFAULT_PORTS if ports is None else ports,
                             lan_consent=lan_consent, lan_hosts=lan_hosts,
                             lan_urls=lan_urls, include_env=include_env)
    found: list[tuple[str, str, list[str]]] = []
    seen: set[str] = set()
    for root in roots:
        if deadline is not None and time.monotonic() >= deadline:
            break                       # budget spent: keep what we have
        key = normalize_url(root)
        if key in seen:
            continue
        request_headers = {**(headers or {}), **_auth_headers(root, auth)}
        # One unresponsive listener must not starve later healthy candidates:
        # cap each candidate probe to a small slice of the shared budget.
        candidate_deadline = deadline
        if deadline is not None:
            candidate_deadline = min(
                deadline,
                time.monotonic() + max(0.5, float(timeout) * 4.0))
        result = _probe_root(root, timeout, request_headers or None,
                             candidate_deadline)
        if result is not None:
            seen.add(key)
            found.append(result)
    return found


# The explainable scan (WP-9317 P1 slice 17B) reports what it probed, so a
# doctor report can explain an empty result and guide offline recovery.
SCAN_VERSION = 1


def scan_servers(timeout: float = 2.0, urls=(), ports=None,
                 profile_urls=(), headers=None, budget=None, deadline=None,
                 auth=None, lan_consent: bool = False, lan_hosts=(),
                 lan_urls=(), include_env: bool = True) -> dict:
    """The explainable discovery scan: same probes as `discover_servers`, but
    every candidate carries its evidence.

    Each candidate is one of:

        found       a server answered: `label`, `base_url` and `models` are
                    the same values `discover_servers` returns, and
                    `evidence` maps every probed endpoint to whether it
                    answered (the fingerprint's "why")
        unreachable nothing was listening on the candidate's port
        no-answer   something listened, but no known endpoint answered

    The result is plain JSON-serializable data -- deterministic for the same
    server behavior -- so the doctor can fold it into a reproducible report:

        {"version": SCAN_VERSION, "servers": [...], "candidates": [...],
         "unreachable": [roots], "no_answer": [roots]}

    `servers` holds the `(label, base_url, [model ids])` tuples
    `discover_servers` returns, in the same order. Budgets, deadlines and
    per-server `auth` behave exactly as in `discover_servers`. A LAN candidate
    skipped without `lan_consent` appears as `lan-consent-required` under
    `candidates` and `lan.skipped`, never as unreachable/no-answer.
    """
    if deadline is None and budget is not None:
        deadline = time.monotonic() + max(0.0, float(budget))
    roots, skipped_lan, scanned_lan = _candidate_plan(
        urls, profile_urls, DEFAULT_PORTS if ports is None else ports,
        lan_consent=lan_consent, lan_hosts=lan_hosts, lan_urls=lan_urls,
        include_env=include_env)
    servers: list[tuple[str, str, list[str]]] = []
    candidates: list[dict] = []
    unreachable: list[str] = []
    no_answer: list[str] = []
    auth_required: list[str] = []
    skipped_candidates: list[dict] = []
    for root in skipped_lan:
        skipped_candidates.append({
            "root": root, "status": "lan-consent-required", "label": "",
            "base_url": "", "models": [],
            "evidence": {"consent_required": True}})
    seen: set[str] = set()
    for root in roots:
        if deadline is not None and time.monotonic() >= deadline:
            break                       # budget spent: keep what we have
        key = normalize_url(root)
        if key in seen:
            continue
        request_headers = {**(headers or {}), **_auth_headers(root, auth)}
        candidate_deadline = deadline
        if deadline is not None:
            candidate_deadline = min(
                deadline,
                time.monotonic() + max(0.5, float(timeout) * 4.0))
        if not _listening(root, timeout, candidate_deadline):
            unreachable.append(root)
            candidates.append({"root": root, "status": "unreachable",
                               "label": "", "base_url": "", "models": [],
                               "evidence": {}})
            continue
        evidence: dict = {}
        result = _probe_root(root, timeout, request_headers or None,
                             candidate_deadline, evidence=evidence)
        if result is None:
            # Distinguish a listening but auth-gated runtime (HTTP 401/403,
            # e.g. LM Studio with a token requirement) from a plain no-answer
            # listener so doctor/onboarding can report a clean notice instead
            # of a generic failure.
            auth_code = 0
            for path in ("/v1/models", "/api/v1/models", "/api/v0/models"):
                t = _slice(timeout, deadline)
                if t <= 0:
                    break
                try:
                    resp = requests.get(root + path,
                                        headers=request_headers or None,
                                        timeout=t)
                except Exception:
                    # Connection refused/timeout/reset: nothing is listening
                    # (or the root stopped answering), so stop probing instead
                    # of firing more requests at a dead endpoint.
                    break
                if resp is None:
                    break
                status = getattr(resp, "status_code", 0)
                if status in (401, 403):
                    auth_code = int(status)
                    break
                # Any HTTP response (including 404) means a listening HTTP
                # server; only then is it worth asking the next path.
            if auth_code:
                auth_required.append(root)
                candidates.append({
                    "root": root, "status": "auth-required",
                    "label": "", "base_url": "", "models": [],
                    "evidence": {**evidence, "auth_required": True,
                                 "http_status": auth_code}})
                continue
            no_answer.append(root)
            candidates.append({"root": root, "status": "no-answer",
                               "label": "", "base_url": "", "models": [],
                               "evidence": evidence})
            continue
        label, base_url, ids = result
        seen.add(key)
        servers.append(result)
        candidates.append({"root": root, "status": "found", "label": label,
                           "base_url": base_url, "models": ids,
                           "evidence": evidence})
    return {"version": SCAN_VERSION, "servers": servers,
            "candidates": candidates + skipped_candidates,
            "unreachable": unreachable, "no_answer": no_answer,
            "auth_required": auth_required,
            "lan": {"consent": bool(lan_consent),
                    "scanned": list(scanned_lan),
                    "skipped": list(skipped_lan),
                    "hosts": _lan_host_list(lan_hosts)
                    if lan_consent else []}}


def _quant_of(entry: dict) -> str:
    """The quantization for a model entry, from the `@q4_k_m` id suffix or
    Ollama's `details.quantization_level`; "" when unknown."""
    mid = _model_id(entry) or ""
    if "@" in mid:
        return mid.partition("@")[2]
    details = entry.get("details") or {}
    return str(details.get("quantization_level") or "")


def list_models(base_url: str, timeout: float = 5.0, headers=None) -> list[str]:
    """Model ids from a server's OpenAI-compatible listing (hosted or local),
    tried with both `/v1` and `/api/v1`. Hosted callers pass an Authorization
    header in `headers`."""
    root = _root(base_url)
    for prefix in ("/v1", "/api/v1"):
        entries = _list_entries(root + prefix + "/models", timeout, headers)
        if entries is not None:
            return [mid for m in entries if (mid := _model_id(m))]
    return []


def describe_models(base_url: str, timeout: float = 5.0, headers=None,
                    vram_gb: int = 0, deadline=None, auth=None,
                    ram_gb: float = 0,
                    include_install_status: bool = False) -> list[dict]:
    """The scan's per-model view of one server.

    Lists the server's models, attaches the metadata the scan needs
    (`size_bytes`, `context_length`, `quant`) via `LLMClient.model_info(model)`,
    and marks `loaded` where the server reports resident state (`True` loaded,
    `False` not loaded, `None` unknown). Embedding models and models too big
    for `vram_gb` (0 = no filter) are dropped. Each record carries `id`,
    `base_url`, `loaded`.

    `deadline` (a monotonic timestamp) bounds the listing probes and stops the
    per-model metadata walk once the shared scan budget is spent, returning
    the models described so far. `auth` resolves the per-server credentials
    from `discover_servers`' mapping (or `headers` can carry them directly);
    the key is also given to the metadata client, so a key-protected Strata's
    `loaded` state and context window are not lost to a 401."""
    from .config import Config
    from .llm import LLMClient

    root = _root(base_url)
    headers = {**(headers or {}), **_auth_headers(base_url, auth)} or None
    entries = None
    for prefix in ("/v1", "/api/v1"):
        got = _list_entries(root + prefix + "/models", timeout, headers,
                            deadline)
        if got is not None:
            entries = got
            break
    if entries is None:
        label = _fingerprint(root, timeout, headers, deadline)
        if label == "Ollama":
            entries = _ollama_entries(root, timeout, headers, deadline)
        elif label == "LM Studio":
            entries = _list_entries(root + "/api/v0/models", timeout, headers,
                                    deadline)
        elif label in ("Strata", "Avalon"):
            entries = _strata_entries(root, timeout, headers, deadline)
    entries = entries or []

    cfg = Config()
    cfg.base_url = base_url
    # The metadata walk (loaded state, /props context) goes through LLMClient,
    # which reads the key from cfg rather than this function's headers.
    auth_header = str((headers or {}).get("Authorization") or "")
    if auth_header.lower().startswith("bearer "):
        cfg.api_key = auth_header[7:].strip()
    client = LLMClient(cfg)
    states = client.loaded_models() or {}

    out: list[dict] = []
    for entry in entries:
        if deadline is not None and time.monotonic() >= deadline:
            break                       # budget spent: keep the models so far
        mid = _model_id(entry)
        if not mid or looks_embedding(entry):
            continue
        info: dict = {}
        try:
            info = client.model_info(mid) or {}
        except Exception:
            info = {}
        rec: dict = {"id": mid, "base_url": base_url}
        # Strata/Avalon's /health reports whether the server's authenticated
        # endpoints need a key; carry it so the scan can offer an api_key/
        # api_key_env on import without a second probe.
        if entry.get("requires_api_key") is not None:
            rec["requires_api_key"] = bool(entry["requires_api_key"])
        status = entry.get("status")
        status = (str(status.get("value") or "").lower()
                  if isinstance(status, dict) else "")
        # Lemonade answers LM Studio's /api/v0/models with entries that omit
        # `state`; that is "unknown", not "unloaded" (which would make the
        # default scan drop every model and exit 1).
        state = str(states.get(mid) or "").strip().lower()
        if state and state != "unknown":
            rec["loaded"] = state == "loaded"
        elif status in ("loaded", "unloaded"):
            # llama-server's router and Strata/Avalon use the same shape.
            rec["loaded"] = status == "loaded"
        elif "loaded" in entry:
            # Strata/Avalon's /health marker, when the authenticated listing
            # (and therefore `states`) was unavailable.
            rec["loaded"] = bool(entry["loaded"])
        else:
            rec["loaded"] = None
        # Preserve the server metadata that classifies a model's modality:
        # Lemonade reports `labels` (e.g. ["image"]) and a `recipe` name (e.g.
        # "sd-cpp", "flux") on its /v1/models and /api/v1/models entries.
        labels = entry.get("labels")
        if isinstance(labels, (list, tuple)):
            rec["labels"] = [str(x) for x in labels]
        elif labels:
            rec["labels"] = str(labels)
        recipe = entry.get("recipe")
        if recipe:
            rec["recipe"] = str(recipe)
        if info.get("size_bytes"):
            rec["size_bytes"] = int(info["size_bytes"])
        ctx = info.get("context_length") or entry.get("context_length") \
            or entry.get("max_context_length") or entry.get("max_model_len")
        if ctx:
            try:
                rec["context_length"] = int(ctx)
            except (TypeError, ValueError):
                pass
        quant = _quant_of(entry)
        if quant:
            rec["quant"] = quant
        if vram_gb and too_big_for_vram(rec.get("size_bytes"), vram_gb):
            continue
        if include_install_status:
            # Every model listed by a local inference server is already on
            # disk (loaded is resident state, not installation state).
            annotate_model_record(rec, installed=True, vram_gb=vram_gb,
                                  ram_gb=ram_gb)
        out.append(rec)
    return out


def detected_hardware_memory() -> dict:
    """Best-effort local RAM/VRAM totals in GB (offline, cached, no network).

    Used as the RAM fallback when no explicit `vram_gb` is available for fit
    classification. Returns zeros when no reader is available.
    """
    try:
        from . import profiler
        snap = profiler.snapshot() or {}
        ram = float((snap.get("ram") or {}).get("total_gb")
                    or snap.get("ram_total_gb") or 0.0)
        vram = float((snap.get("vram") or {}).get("total_gb")
                     or snap.get("vram_total_gb") or 0.0)
        return {"ram_gb": round(max(0.0, ram), 2),
                "vram_gb": round(max(0.0, vram), 2)}
    except Exception:
        return {"ram_gb": 0.0, "vram_gb": 0.0}


def model_fit_classification(*, model_id: str = "", size_bytes: int = 0,
                             size_gb: float | None = None,
                             vram_gb: float | None = 0,
                             ram_gb: float | None = 0,
                             auto_detect: bool = False) -> dict:
    """Structured hardware-fit classification for a local model.

    Returns ``classification`` in ``fits`` / ``tight`` / ``too_large`` /
    ``unknown`` and an honest ``label`` (``Fits VRAM``, ``Tight``,
    ``Too large for VRAM``, ``Fit unknown``), with the size and memory inputs
    that produced the verdict. VRAM (80% usable budget) wins when known; RAM
    (50% usable budget) is the fallback when VRAM is unknown. Pure and offline:
    a model id is parsed locally for parameter count/quantization, and
    ``auto_detect=True`` may read the cached local hardware snapshot when both
    memory arguments are zero. Unknown size/memory stays ``unknown`` rather
    than guessing.
    """
    try:
        vram = float(vram_gb or 0.0)
    except (TypeError, ValueError):
        vram = 0.0
    try:
        ram = float(ram_gb or 0.0)
    except (TypeError, ValueError):
        ram = 0.0
    if auto_detect and vram <= 0 and ram <= 0:
        mem = detected_hardware_memory()
        vram, ram = mem["vram_gb"], mem["ram_gb"]
    try:
        bytes_val = int(size_bytes or 0)
    except (TypeError, ValueError):
        bytes_val = 0
    if bytes_val <= 0 and size_gb:
        try:
            bytes_val = int(float(size_gb) * _GIB)
        except (TypeError, ValueError):
            bytes_val = 0
    weights_gb = round(bytes_val / _GIB, 3) if bytes_val > 0 else 0.0
    quant = ""
    total_b = active_b = 0.0
    if weights_gb <= 0 and model_id:
        try:
            from . import setup_wizard
            info = setup_wizard.model_fit_info(
                model_id, vram_gb=vram or None, ram_gb=ram or None)
            weights_gb = float(info.get("weights_gb") or 0.0)
            total_b = float(info.get("total_params_b") or 0.0)
            active_b = float(info.get("active_params_b") or 0.0)
            quant = str(info.get("quant") or "")
            required_gb = float(info.get("required_gb") or 0.0)
        except Exception:
            required_gb = 0.0
    else:
        required_gb = round(weights_gb * 1.15, 3) if weights_gb > 0 else 0.0
    if bytes_val > 0:
        try:
            from . import profiler
            quant = profiler._quant_from_name(str(model_id or "")) or quant
        except Exception:
            pass
    if vram > 0:
        available_gb = round(vram * 0.80, 3)
        basis = "vram"
    elif ram > 0:
        available_gb = round(ram * 0.50, 3)
        basis = "ram"
    else:
        available_gb = 0.0
        basis = "none"
    if available_gb <= 0 or required_gb <= 0:
        classification = "unknown"
        headroom_gb = None
        fits: bool | None = None
    else:
        headroom_gb = round(available_gb - required_gb, 3)
        if headroom_gb < 0:
            classification = "too_large"
            fits = False
        elif headroom_gb < max(1.0, required_gb * 0.15):
            classification = "tight"
            fits = True
        else:
            classification = "fits"
            fits = True
    label = FIT_LABELS.get(classification, FIT_LABELS["unknown"])
    # A RAM-only budget (VRAM unknown/zero) must never claim a VRAM fit:
    # expose honest RAM-basis labels while keeping FIT_LABELS as the stable
    # VRAM-basis contract for CLI/GUI/i18n consumers.
    if basis == "ram":
        if classification == "fits":
            label = "Fits RAM"
        elif classification == "tight":
            label = "Tight in RAM"
        elif classification == "too_large":
            label = "Too large for RAM"
    return {
        "classification": classification,
        "fit_class": classification,
        "label": label,
        "fit_label": label,
        "fits": fits,
        "recommended": classification in ("fits", "tight", "unknown"),
        "size_bytes": int(bytes_val),
        "size_gb": round(bytes_val / _GIB, 3) if bytes_val else 0.0,
        "weights_gb": weights_gb,
        "required_gb": required_gb,
        "available_gb": available_gb,
        "headroom_gb": headroom_gb,
        "vram_gb": round(vram, 2),
        "ram_gb": round(ram, 2),
        "fit_basis": basis,
        "basis": basis,
        "quant": quant,
        "total_params_b": total_b,
        "active_params_b": active_b,
    }


def annotate_model_record(rec: dict, *, installed: bool = True,
                          vram_gb: float | None = 0,
                          ram_gb: float | None = 0,
                          auto_detect: bool = False) -> dict:
    """Add honest install + fit fields to one model payload record in place.

    Installed models get ``installed`` / ``installed_locally`` /
    ``available_locally`` = True, the stable label ``Already installed
    locally`` and zero download fields so no surface ever prints
    ``download ~X GB`` for them. Fit classification is added for every
    record (``fit_class`` / ``fit_label`` / ``fits`` / ``fit_info``).
    """
    fit = model_fit_classification(
        model_id=str(rec.get("id") or rec.get("model_id")
                     or rec.get("model") or ""),
        size_bytes=int(rec.get("size_bytes") or 0),
        size_gb=(rec.get("size_gb")
                 if rec.get("size_gb") is not None else None),
        vram_gb=vram_gb, ram_gb=ram_gb, auto_detect=auto_detect)
    # model_fit_classification already carries honest RAM-basis labels
    # ("Fits RAM" / "Tight in RAM"); keep both top-level keys and the nested
    # fit_info consistent for every scan/GUI/TUI consumer.
    label = fit["fit_label"]
    rec.update({
        "fit": fit["classification"],
        "fit_class": fit["classification"],
        "fit_classification": fit["classification"],
        "fit_label": label,
        "label": label,
        "fit_basis": fit.get("fit_basis", ""),
        "fits": fit["fits"],
        "fit_recommended": fit["recommended"],
        "fit_info": fit,
        "size_gb": rec.get("size_gb") or fit["size_gb"],
        "vram_gb": fit["vram_gb"],
        "ram_gb": fit["ram_gb"],
    })
    if installed:
        rec.update({
            "installed": True,
            "installed_locally": True,
            "available_locally": True,
            "installed_label": INSTALLED_LOCALLY_LABEL,
            "install_label": INSTALLED_LOCALLY_LABEL,
            "download_mb": 0,
            "download_gb": 0.0,
            "requires_download": False,
            "download_required": False,
            "download_copy": INSTALLED_LOCALLY_LABEL,
        })
    return rec


def install_fields(installed: bool = True) -> dict:
    """The stable install-status fields shared by discovery/setup payloads."""
    if installed:
        return {
            "installed": True,
            "installed_locally": True,
            "available_locally": True,
            "installed_label": INSTALLED_LOCALLY_LABEL,
            "install_label": INSTALLED_LOCALLY_LABEL,
            "download_mb": 0,
            "download_gb": 0.0,
            "requires_download": False,
            "download_required": False,
            "download_copy": INSTALLED_LOCALLY_LABEL,
        }
    return {
        "installed": False,
        "installed_locally": False,
        "available_locally": False,
        "installed_label": "",
        "install_label": "",
    }


def looks_embedding(entry: dict) -> bool:
    """True when a model entry is an embedding model, from its `type` field or
    its name. Embedding models cannot run the harness, so the scan drops them."""
    if str(entry.get("type", "")).lower() in ("embedding", "embeddings"):
        return True
    name = str(_model_id(entry) or "").lower()
    return any(marker in name for marker in _EMBEDDING_NAME_MARKERS)


def too_big_for_vram(size_bytes: int, vram_gb: int) -> bool:
    """True when a model's weights cannot fit in `vram_gb`. Unknown size or
    VRAM (0) means "can't tell", so it is not flagged."""
    if not size_bytes or not vram_gb:
        return False
    return int(size_bytes) > int(vram_gb) * _GIB


# ---------------------------------------------------------------------------
# Local LoRA adapter discovery (WP-91002B)
# ---------------------------------------------------------------------------

_LORA_ADAPTER_DIRS_ENV = "PEDACITO_LORA_ADAPTER_DIRS"
_LORA_MAX_FILES = 200


def _lora_cfg_value(cfg, key, default=None):
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def lora_target_context(cfg=None, *, profile=None, root=None, base_url=None,
                        provider=None, server_kind=None, model=None) -> dict:
    """Resolve the adapter-discovery context for a cfg/profile/url.

    `cfg` may be a Config, a profile body mapping, or None. Explicit keyword
    overrides win; otherwise a named profile body is layered over `cfg`.
    Pure data: no network or filesystem access.
    """
    body: dict = {}
    if cfg is not None and profile:
        profiles = _lora_cfg_value(cfg, "profiles", {}) or {}
        if isinstance(profiles, dict):
            candidate = profiles.get(profile)
            if isinstance(candidate, dict):
                body = candidate

    def pick(key, override):
        if override is not None:
            return override
        if key in body and body.get(key) not in (None, ""):
            return body.get(key)
        return _lora_cfg_value(cfg, key, "")

    base = str(pick("base_url", base_url) or "").strip()
    prov = str(pick("provider", provider) or "").strip()
    kind = str(pick("server_kind", server_kind) or "").strip()
    mid = str(pick("model", model) or "").strip()
    raw_dirs = []
    if profile and isinstance(body, dict):
        body_dirs = body.get("lora_adapter_dirs")
        if isinstance(body_dirs, (list, tuple)):
            raw_dirs.extend(body_dirs)
        elif isinstance(body_dirs, str) and body_dirs.strip():
            raw_dirs.append(body_dirs)
    if not raw_dirs and cfg is not None:
        cfg_dirs = _lora_cfg_value(cfg, "lora_adapter_dirs", ()) or ()
        if isinstance(cfg_dirs, str):
            cfg_dirs = (cfg_dirs,)
        if isinstance(cfg_dirs, (list, tuple)):
            raw_dirs.extend(cfg_dirs)
    env_dirs = os.environ.get(_LORA_ADAPTER_DIRS_ENV, "")
    if env_dirs:
        for chunk in env_dirs.split(","):
            for item in chunk.split(os.pathsep):
                if item.strip():
                    raw_dirs.append(item.strip())
    dirs: list[str] = []
    seen_dirs: set[str] = set()
    for raw in raw_dirs:
        text = str(raw or "").strip()
        if text and text not in seen_dirs:
            seen_dirs.add(text)
            dirs.append(text)

    # Resolve the effective root for relative adapter directories.
    eff_root = root
    if eff_root is None and cfg is not None:
        eff_root = _lora_cfg_value(cfg, "_root", None)
    hosted = bool(_lora_cfg_value(cfg, "_hosted_server", False))
    tier = str(_lora_cfg_value(cfg, "active_tier", "")
               or _lora_cfg_value(cfg, "tier", "") or "").strip().lower()
    if tier == "hosted":
        hosted = True
    is_local = False
    if base:
        scope = url_scope(base)
        is_local = (scope in ("loopback", "lan")) and not hosted
    compatible = False
    if is_local:
        try:
            from .lora import lora_passthrough_supported
            if cfg is not None:
                compatible = bool(lora_passthrough_supported(cfg))
            else:
                from types import SimpleNamespace
                compatible = bool(lora_passthrough_supported(SimpleNamespace(
                    base_url=base, provider=prov, server_kind=kind,
                    _hosted_server=hosted, active_tier=tier)))
        except Exception:
            compatible = True
    elif not base and not hosted:
        # No endpoint supplied: configured local files are still usable.
        compatible = True
    return {
        "base_url": base,
        "provider": prov,
        "server_kind": kind,
        "model": mid,
        "dirs": dirs,
        "root": eff_root,
        "is_local": is_local,
        "compatible": compatible,
        "hosted": hosted,
    }


def _expand_adapter_dirs(raw_dirs, root=None) -> list:
    from pathlib import Path
    out = []
    seen: set[str] = set()
    for raw in raw_dirs or ():
        try:
            text = str(raw or "").strip()
            if not text:
                continue
            p = Path(text).expanduser()
            if not p.is_absolute() and root:
                p = Path(str(root)).expanduser() / p
            p = p.resolve(strict=False)
            if not p.is_dir():
                continue
            key = str(p)
            if key not in seen:
                seen.add(key)
                out.append(p)
        except (OSError, ValueError, RuntimeError):
            continue
    return out


def _scan_lora_adapter_files(dirs, *, max_files: int = _LORA_MAX_FILES,
                             deadline=None) -> list[dict]:
    """Bounded, non-raising scan of local `.gguf` adapter files."""
    from pathlib import Path
    found: list[dict] = []
    seen_paths: set[str] = set()
    max_files = max(1, int(max_files or _LORA_MAX_FILES))
    for base in dirs:
        if len(found) >= max_files:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        visited_dirs = 0
        try:
            walker = os.walk(str(base), followlinks=False)
            for current, dirnames, filenames in walker:
                visited_dirs += 1
                if len(found) >= max_files or visited_dirs > 2000:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                try:
                    depth = len(Path(current).relative_to(base).parts)
                except ValueError:
                    depth = 0
                sort_dirs = []
                if depth < 4:
                    for d in sorted(dirnames):
                        if d.startswith(".") or d in ("__pycache__",
                                                       "node_modules"):
                            continue
                        sort_dirs.append(d)
                dirnames[:] = sort_dirs
                for filename in sorted(filenames):
                    if len(found) >= max_files:
                        break
                    if deadline is not None \
                            and time.monotonic() >= deadline:
                        break
                    if not filename.lower().endswith(".gguf"):
                        continue
                    p = Path(current) / filename
                    try:
                        if p.is_symlink() or not p.is_file():
                            continue
                        key = str(p.resolve(strict=False))
                        if key in seen_paths:
                            continue
                        st = p.stat()
                    except OSError:
                        continue
                    seen_paths.add(key)
                    found.append({
                        "id": key,
                        "name": p.stem or p.name,
                        "source": "file",
                        "path": key,
                        "advertised": False,
                        "compatible": True,
                        "mtime_ns": int(st.st_mtime_ns),
                        "size_bytes": int(st.st_size),
                    })
        except (OSError, ValueError):
            continue
    found.sort(key=lambda item: str(item.get("path") or "").casefold())
    return found


def _adapter_from_server_item(item, *, base_url: str = "") -> dict | None:
    """Normalise one server-advertised adapter value into the public record."""
    path = ""
    raw_id = ""
    name = ""
    extra: dict = {}
    if isinstance(item, str):
        raw_id = item.strip()
        if not raw_id:
            return None
        looks_path = (raw_id.lower().endswith(".gguf")
                      or os.path.isabs(raw_id)
                      or "/" in raw_id or "\\" in raw_id)
        if looks_path:
            path = raw_id
            name = raw_id.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            if name.lower().endswith(".gguf"):
                name = name[:-5]
        else:
            name = raw_id
    elif isinstance(item, dict):
        path = str(item.get("path") or item.get("file")
                   or item.get("adapter_path") or item.get("source_path")
                   or "").strip()
        raw_id = str(item.get("id") or item.get("name")
                     or item.get("model") or item.get("adapter")
                     or item.get("alias") or path or "").strip()
        if not raw_id:
            return None
        if not path and (raw_id.lower().endswith(".gguf")
                         or os.path.isabs(raw_id)):
            path = raw_id
        name = str(item.get("name") or item.get("alias") or "").strip()
        if not name:
            if path:
                base = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                name = base[:-5] if base.lower().endswith(".gguf") else base
            else:
                name = raw_id
        # llama.cpp /lora-adapters reports numeric ids plus a path; the path is
        # the useful stable identifier for that server.
        if raw_id.isdigit() and path:
            raw_id = path
        for key in ("mtime_ns", "size_bytes"):
            try:
                if item.get(key) is not None:
                    extra[key] = int(item[key])
            except (TypeError, ValueError):
                pass
    else:
        return None
    if not raw_id:
        return None
    rec = {
        "id": raw_id,
        "name": name or raw_id,
        "source": "server",
        "path": path,
        "advertised": True,
        "compatible": True,
    }
    rec.update(extra)
    return rec


def _collect_adapter_items(value, *, base_url: str = "") -> list[dict]:
    out: list[dict] = []
    if isinstance(value, (list, tuple)):
        for item in value:
            rec = _adapter_from_server_item(item, base_url=base_url)
            if rec is not None:
                out.append(rec)
    elif isinstance(value, dict):
        # A single adapter object, or a name->adapter table.
        if any(k in value for k in ("id", "name", "path", "adapter", "model",
                                    "alias", "file")):
            rec = _adapter_from_server_item(value, base_url=base_url)
            if rec is not None:
                out.append(rec)
        else:
            for key in sorted(value, key=lambda x: str(x)):
                val = value[key]
                if isinstance(val, str) and val.strip():
                    rec = _adapter_from_server_item(
                        {"id": str(key), "path": val}, base_url=base_url)
                elif isinstance(val, dict):
                    merged = dict(val)
                    merged.setdefault("id", str(key))
                    rec = _adapter_from_server_item(merged, base_url=base_url)
                else:
                    rec = None
                if rec is not None:
                    out.append(rec)
    elif isinstance(value, str) and value.strip():
        rec = _adapter_from_server_item(value, base_url=base_url)
        if rec is not None:
            out.append(rec)
    return out


_LORA_META_KEYS = ("lora_adapters", "loaded_lora_adapters", "adapters",
                   "lora", "adapter")


def _collect_nested_metadata_adapters(value, *, base_url: str = "",
                                      depth: int = 2) -> list[dict]:
    """Find advertised adapters under known metadata keys, a few levels deep."""
    out: list[dict] = []
    if depth < 0:
        return out
    if isinstance(value, dict):
        for key, val in value.items():
            k = str(key or "").strip().lower()
            if k in _LORA_META_KEYS:
                out.extend(_collect_adapter_items(val, base_url=base_url))
            elif isinstance(val, (dict, list, tuple)) and depth > 0:
                out.extend(_collect_nested_metadata_adapters(
                    val, base_url=base_url, depth=depth - 1))
    elif isinstance(value, (list, tuple)) and depth > 0:
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                out.extend(_collect_nested_metadata_adapters(
                    item, base_url=base_url, depth=depth - 1))
    return out


def _probe_server_lora_adapters(base_url: str, timeout: float, headers=None,
                                deadline=None) -> list[dict]:
    """GET-only probe of local server-advertised LoRA adapters.

    Supports llama.cpp `GET /lora-adapters` + `/props`, vLLM adapter entries in
    `/v1/models` (entries carrying `parent`/`root`), and Lemonade/other local
    servers that advertise adapters in model metadata. Never POSTs and never
    triggers a load or download; every failure is swallowed.
    """
    raw = str(base_url or "").strip()
    if not raw:
        return []
    root = _root(raw)
    timeout = max(0.05, min(float(timeout or 1.0), 2.0))
    found: list[dict] = []

    def add(records):
        for rec in records:
            if rec:
                rec["compatible"] = True
                found.append(rec)

    def get_json(path: str):
        if deadline is not None and time.monotonic() >= deadline:
            return None
        resp = _get(root + path, timeout, headers, deadline)
        return _data(resp) if resp is not None else None

    try:
        # llama.cpp server: list of loaded adapters.
        data = get_json("/lora-adapters")
        add(_collect_adapter_items(data, base_url=raw))
        add(_collect_nested_metadata_adapters(data, base_url=raw, depth=1))
    except Exception:
        pass
    try:
        props = get_json("/props")
        if props is not None:
            add(_collect_nested_metadata_adapters(props, base_url=raw,
                                                  depth=2))
    except Exception:
        pass
    for adapter_path in ("/adapters", "/api/v1/adapters"):
        try:
            if deadline is not None and time.monotonic() >= deadline:
                break
            data = get_json(adapter_path)
            add(_collect_adapter_items(data, base_url=raw))
            add(_collect_nested_metadata_adapters(data, base_url=raw, depth=1))
        except Exception:
            pass
    for path in ("/v1/models", "/api/v1/models"):
        try:
            if deadline is not None and time.monotonic() >= deadline:
                break
            data = get_json(path)
            entries = _entries_from(data) or []
            if isinstance(data, dict):
                add(_collect_nested_metadata_adapters(data, base_url=raw,
                                                      depth=1))
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                add(_collect_nested_metadata_adapters(entry, base_url=raw,
                                                      depth=1))
                mid = _model_id(entry) or ""
                parent = (entry.get("parent") or entry.get("root")
                          or entry.get("base_model") or "")
                if mid and parent and str(parent) != mid:
                    # vLLM lists loaded LoRA adapters as model entries whose
                    # parent/root names the base model.
                    rec = _adapter_from_server_item(
                        {"id": mid, "name": mid, "model": mid,
                         "parent": str(parent)}, base_url=raw)
                    if rec is not None:
                        found.append(rec)
                elif mid and (entry.get("is_lora")
                              or entry.get("lora_adapter") is True):
                    rec = _adapter_from_server_item(
                        {"id": mid, "name": mid}, base_url=raw)
                    if rec is not None:
                        found.append(rec)
        except Exception:
            continue
    return found


def discover_lora_adapters(cfg=None, *, root=None, profile=None,
                           base_url=None, provider=None, server_kind=None,
                           model=None, dirs=None, headers=None,
                           timeout: float = 1.0, deadline=None,
                           include_server: bool = True,
                           include_files: bool = True,
                           max_files: int = _LORA_MAX_FILES) -> list[dict]:
    """Discover local LoRA adapters from a local server and/or local files.

    Returns a deterministic list of dicts::

        {"id": str, "name": str, "source": "server"|"file",
         "path": str, "advertised": bool, "compatible": bool,
         optional "mtime_ns": int, "size_bytes": int}

    Server discovery is GET-only, probes only a loopback/LAN endpoint (never a
    hosted/external API), uses short timeouts, and never triggers downloads or
    raises when a server is unreachable or advertises nothing. File discovery
    scans the configured `lora_adapter_dirs` / `PEDACITO_LORA_ADAPTER_DIRS`
    (bounded, `~` expanded, missing directories skipped) for `*.gguf` files.
    """
    out: list[dict] = []
    try:
        if dirs is None and base_url is None and isinstance(cfg, (str, bytes)):
            dirs = [str(cfg)]
            cfg = None
        elif dirs is None and base_url is None and isinstance(cfg, (list, tuple)):
            dirs = list(cfg)
            cfg = None
        elif dirs is None and base_url is None and hasattr(cfg, "__fspath__"):
            dirs = [str(cfg)]
            cfg = None
        ctx = lora_target_context(
            cfg, profile=profile, root=root, base_url=base_url,
            provider=provider, server_kind=server_kind, model=model)
        if deadline is None:
            # A small overall cap so a GUI settings payload never stalls on a
            # slow local/LAN host.
            try:
                deadline = time.monotonic() + min(
                    2.0, max(0.2, float(timeout) * 4.0))
            except (TypeError, ValueError):
                deadline = time.monotonic() + 2.0
        raw_dirs = list(dirs) if dirs is not None else ctx.get("dirs", [])
        if dirs is not None and ctx.get("dirs"):
            # Explicit caller directories replace configured ones.
            raw_dirs = list(dirs)
        try:
            max_files_i = max(1, int(max_files or _LORA_MAX_FILES))
        except (TypeError, ValueError):
            max_files_i = _LORA_MAX_FILES

        def add(records):
            seen = {str(r.get("id") or "").casefold() for r in out}
            for rec in records or ():
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("id") or "").strip()
                if not rid or rid.casefold() in seen:
                    continue
                seen.add(rid.casefold())
                out.append(rec)

        if include_server and ctx.get("is_local") and ctx.get("base_url"):
            try:
                server_records = _probe_server_lora_adapters(
                    ctx["base_url"], timeout, headers=headers,
                    deadline=deadline)
                compat = bool(ctx.get("compatible", True))
                for rec in server_records:
                    rec["compatible"] = bool(rec.get("compatible", True)
                                             and compat)
                add(server_records)
            except Exception:
                pass
        if include_files:
            try:
                dirs_expanded = _expand_adapter_dirs(
                    raw_dirs, root=ctx.get("root"))
                file_records = _scan_lora_adapter_files(
                    dirs_expanded, max_files=max_files_i, deadline=deadline)
                if ctx.get("base_url"):
                    file_compat = bool(ctx.get("is_local")
                                       and ctx.get("compatible"))
                else:
                    file_compat = True
                for rec in file_records:
                    rec["compatible"] = file_compat
                add(file_records)
            except Exception:
                pass
        return out
    except Exception:
        return out


def discover_lora_adapters_for_profile(cfg, profile_name: str = "", *,
                                       root=None, **kwargs) -> list[dict]:
    """`discover_lora_adapters` for one profile of `cfg` (or the active one)."""
    try:
        name = str(profile_name or getattr(cfg, "active_profile", "") or "")
        if not name and isinstance(cfg, dict):
            name = str(cfg.get("active_profile") or "")
        return discover_lora_adapters(
            cfg, profile=name or None, root=root, **kwargs)
    except Exception:
        return []


def discover_lora_adapters_for_url(base_url: str, *, provider: str = "",
                                   server_kind: str = "", dirs=(),
                                   headers=None, timeout: float = 1.0,
                                   deadline=None, include_server: bool = True,
                                   include_files: bool = True,
                                   max_files: int = _LORA_MAX_FILES) -> list[dict]:
    """`discover_lora_adapters` for an explicit local base URL."""
    return discover_lora_adapters(
        None, base_url=base_url, provider=provider, server_kind=server_kind,
        dirs=list(dirs or ()), headers=headers, timeout=timeout,
        deadline=deadline, include_server=include_server,
        include_files=include_files, max_files=max_files)
