"""Doctor service: explainable local-health checks, reproducible reports.

WP-9317 P1 (slice 17B). The doctor answers "what is wrong with my local
setup, why, and what should I do?" as DATA: every check is pure over its
inputs (profile bodies, model cards, a discovery scan), nothing is fetched,
written or rendered here, and a report is reproducible -- the same inputs
with the same `now` produce byte-identical JSON.

Checks:

    model_cards          stale (past the TTL), version-drifted or corrupt cards
    chat_templates       broken chat templates (unbalanced Jinja-style tags)
    reasoning_parsers    thinking enabled with no reasoning parse surface, or
                         a card that recorded a parser failure
    vram_fit             a model whose weights do not fit the profile's VRAM
    server_reachability  unreachable / no-answer candidates of a discovery
                         scan, with offline-recovery guidance
    profile_safety       a profile body still carrying denied keys
                         (credentials, commands, permissions, hosted routing)
                         or private paths -- an imported profile must never
                         grant any of these

Every finding carries `evidence` (the numbers or values behind it) and an
`action` (the next step), so a CLI or GUI can explain every line instead of
shrugging. Rendering is a Phase-4 (slice A) concern; this module returns
plain JSON-serializable dicts.
"""

from __future__ import annotations

import json
import shlex
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

REPORT_VERSION = 1

SEVERITIES = ("error", "warning", "info")

# Standard local runtime ports scanned when the configured endpoint is dead.
# 11434: Ollama / some Lemonade builds; 1234: LM Studio; 8080/8000: llama.cpp
# and Lemonade's OpenAI-compatible server.
LOCAL_RUNTIME_PORTS = (11434, 1234, 8080, 8000)
ENDPOINT_PROBE_TIMEOUT = 2.0
LOCAL_SCAN_TIMEOUT = 0.6
LOCAL_SCAN_BUDGET = 2.0

# The checks this service can run, in report order.
CHECK_IDS = ("model_cards", "chat_templates", "reasoning_parsers",
             "vram_fit", "server_reachability", "profile_safety",
             "setup_recommendation")

_GIB = 1024 ** 3


def _finding(check: str, fid: str, severity: str, subject: str,
             message: str, evidence: dict, action: str) -> dict:
    return {"check": check, "id": fid, "severity": severity,
            "subject": subject, "message": message,
            "evidence": evidence, "action": action}


# ------------------------------------------------------------ model cards

def check_model_cards(cards, now: float | None = None) -> list[dict]:
    """Stale, version-drifted or corrupt model cards (WP-9317 P1 slice 17B).

    A card is stale past `modelcard.CARD_TTL_DAYS`, drifted when its version
    is not the current `modelcard.CARD_VERSION`, and corrupt when it is not a
    table at all (or never stamped). Server-metadata-only cards are not
    calibration evidence and are skipped. `now` (wall clock) is injectable so
    the report stays reproducible.
    """
    from . import modelcard
    now = time.time() if now is None else float(now)
    out: list[dict] = []
    for key in sorted(cards or {}):
        card = cards[key]
        if not isinstance(card, dict):
            out.append(_finding(
                "model_cards", f"card:{key}", "error", key,
                f"model card for {key} is not a table; it will be ignored",
                {"key": key, "reason": "corrupt"},
                "drop the card; `pdc calibrate` can measure again"))
            continue
        if card.get("metadata_only"):
            continue
        version = card.get("version")
        ts = card.get("ts", 0)
        try:
            ts = float(ts or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if not ts:
            out.append(_finding(
                "model_cards", f"card:{key}", "warning", key,
                f"model card for {key} has no timestamp",
                {"key": key, "reason": "no timestamp"},
                "re-calibrate so the card carries its measurement time"))
            continue
        age_days = round((now - ts) / 86400, 1)
        reasons: list[str] = []
        if version != modelcard.CARD_VERSION:
            reasons.append(f"version {version} != current "
                           f"{modelcard.CARD_VERSION}")
        if age_days > modelcard.CARD_TTL_DAYS:
            reasons.append(f"age {age_days}d > TTL {modelcard.CARD_TTL_DAYS}d")
        if not reasons:
            continue
        out.append(_finding(
            "model_cards", f"card:{key}", "warning", key,
            f"model card for {key} is stale: " + "; ".join(reasons),
            {"key": key, "version": version, "expected_version":
             modelcard.CARD_VERSION, "age_days": age_days,
             "ttl_days": modelcard.CARD_TTL_DAYS, "reasons": reasons},
            "run `pdc calibrate --recalibrate` to refresh the card"))
    return out


# ------------------------------------------------------------ chat templates

def _template_tag_balance(text: str) -> tuple[int, int, int, int]:
    """(open braces, close braces, open tags, close tags) of a Jinja-style
    chat template: counts of `{{`/`}}` and `{%`/`%}`."""
    return (text.count("{{"), text.count("}}"),
            text.count("{%"), text.count("%}"))


def check_chat_templates(bodies) -> list[dict]:
    """Broken chat templates (WP-9317 P1 slice 17B).

    A template that is not a string, or whose Jinja-style tags do not balance
    (`{{` without `}}`, `{%` without `%}`), cannot render: the server will
    reject it or emit garbage. The finding carries the tag counts as
    evidence. An absent or empty template is "not set", not broken.
    """
    out: list[dict] = []
    for name in sorted(bodies or {}):
        body = bodies[name]
        if not isinstance(body, dict):
            continue
        for key in ("chat_template", "template"):
            value = body.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                out.append(_finding(
                    "chat_templates", f"template:{name}:{key}", "error",
                    name,
                    f"profile '{name}' has a {key} that is not text",
                    {"profile": name, "key": key,
                     "type": type(value).__name__},
                    "replace it with the server's rendered template text"))
                continue
            opens, closes, tag_open, tag_close = \
                _template_tag_balance(value)
            if opens != closes or tag_open != tag_close:
                out.append(_finding(
                    "chat_templates", f"template:{name}:{key}", "error",
                    name,
                    f"profile '{name}' has an unbalanced {key}: "
                    f"{opens} '{{{{' vs {closes} '}}}}', "
                    f"{tag_open} '{{%' vs {tag_close} '%}}'",
                    {"profile": name, "key": key,
                     "open_braces": opens, "close_braces": closes,
                     "open_tags": tag_open, "close_tags": tag_close},
                    "fix the template's braces/tags, or clear it and let "
                    "the server use its built-in template"))
    return out


# ------------------------------------------------------------ reasoning parsers

def _thinking_enabled(body: dict) -> tuple[bool, str]:
    """Whether a profile body asks for thinking/reasoning, and which knob
    asked (the evidence a finding cites)."""
    if bool(body.get("disable_thinking")):
        return False, ""
    level = str(body.get("thinking_level") or "").strip().lower()
    if level and level not in ("none", "off"):
        return True, f"thinking_level={level}"
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    if effort and effort != "default":
        return True, f"reasoning_effort={effort}"
    return False, ""


def _parser_status_of(row: dict) -> str:
    """The reasoning-parser provenance status of a profile row's compat
    diagnostic ("" when the row carries none)."""
    compat = row.get("compat") if isinstance(row, dict) else None
    if not isinstance(compat, dict):
        return ""
    fields = compat.get("fingerprint")
    fields = fields.get("fields") if isinstance(fields, dict) else None
    if not isinstance(fields, dict):
        return ""
    field = fields.get("reasoning_parser")
    if not isinstance(field, dict):
        return ""
    return str(field.get("status") or "")


def check_reasoning_parsers(bodies, rows=None, cards=None) -> list[dict]:
    """Reasoning-parser failures (WP-9317 P1 slice 17B).

    Two explainable failures:

    - a profile asks for thinking/reasoning but the compatibility
      fingerprint's `reasoning_parser` dimension is `unavailable` (no wire
      mechanism was resolved, so thinking replies cannot be parsed);
    - a model card recorded a parser failure in its notes (a `WARNING:` line
      naming a parser/reasoning problem).

    `rows` are the `profiles.list_profiles` records (the compat diagnostic
    rides on them); `cards` the saved model cards.
    """
    from . import inference_opt
    rows_by_name = {str(r.get("name") or ""): r for r in (rows or [])
                    if isinstance(r, dict)}
    out: list[dict] = []
    for name in sorted(bodies or {}):
        body = bodies[name]
        if not isinstance(body, dict):
            continue
        enabled, knob = _thinking_enabled(body)
        if enabled:
            status = _parser_status_of(rows_by_name.get(name, {}))
            if status == inference_opt.UNAVAILABLE:
                out.append(_finding(
                    "reasoning_parsers", f"parser:{name}", "warning", name,
                    f"profile '{name}' enables reasoning ({knob}) but no "
                    "reasoning parse surface is known",
                    {"profile": name, "thinking": knob,
                     "parser_status": status},
                    "run a discovery scan + calibration so the server's "
                    "reasoning wire mechanism is probed"))
        card = None
        if cards and isinstance(cards, dict):
            # The card store keys on (base_url, model): the exact key wins;
            # a model-only match is the fallback when the endpoint spelling
            # differs, and nothing matches when the model is unknown.
            row = rows_by_name.get(name)
            model = str((row or {}).get("model")
                        or (body.get("model") or ""))
            server = str((row or {}).get("server") or "")
            card = cards.get(f"{server.rstrip('/')}|{model}") \
                if model else None
            if not isinstance(card, dict):
                for saved in cards.values():
                    if isinstance(saved, dict) \
                            and str(saved.get("model") or "") == model \
                            and model:
                        card = saved
                        break
        for note in (card or {}).get("notes") or ():
            text = str(note or "").strip()
            low = text.lower()
            if text.upper().startswith("WARNING:") \
                    and ("parser" in low or "reasoning" in low):
                out.append(_finding(
                    "reasoning_parsers", f"parser:{name}:card", "warning",
                    name,
                    f"calibration recorded a reasoning-parser failure for "
                    f"'{name}': {text}",
                    {"profile": name, "note": text},
                    "re-calibrate; if it persists, disable thinking for "
                    "this profile or switch its server"))
    return out


# ------------------------------------------------------------ VRAM fit

def _body_size_bytes(body: dict) -> int:
    for key in ("model_size_bytes", "size_bytes"):
        try:
            size = int(body.get(key) or 0)
        except (TypeError, ValueError):
            size = 0
        if size > 0:
            return size
    return 0


def check_vram_fit(bodies, rows=None, cfg=None) -> list[dict]:
    """Models whose weights do not fit the profile's VRAM (WP-9317 P1 slice
    17B). The size is the profile body's (or the row's, which folds in the
    calibrated card's measurement); the VRAM is the body's pin, else the
    global `cfg.vram_gb`. Unknown size or VRAM means "can't tell", never a
    finding -- the same rule `discovery.too_big_for_vram` uses."""
    from . import discovery
    rows_by_name = {str(r.get("name") or ""): r for r in (rows or [])
                    if isinstance(r, dict)}
    out: list[dict] = []
    for name in sorted(bodies or {}):
        body = bodies[name]
        if not isinstance(body, dict):
            continue
        size = _body_size_bytes(body) or int(
            rows_by_name.get(name, {}).get("size_bytes") or 0)
        if size <= 0:
            continue
        vram = body.get("vram_gb")
        if vram is None and cfg is not None:
            vram = getattr(cfg, "vram_gb", 0)
        try:
            vram = int(vram or 0)
        except (TypeError, ValueError):
            vram = 0
        if not discovery.too_big_for_vram(size, vram):
            continue
        out.append(_finding(
            "vram_fit", f"vram:{name}", "warning", name,
            f"profile '{name}' has a {size / _GIB:.1f} GiB model but only "
            f"{vram} GiB of VRAM; the weights will not fit",
            {"profile": name, "size_bytes": size,
             "size_gib": round(size / _GIB, 2), "vram_gb": vram},
            "use a smaller quantization or model, raise vram_gb, or let "
            "`pdc calibrate` measure the real footprint"))
    return out


# ------------------------------------------------------------ server reachability

def _probe_headers(cfg=None) -> dict:
    """Auth headers for the bounded endpoint probe from a config, if any."""
    headers = {"Accept": "application/json"}
    if cfg is None:
        return headers
    token = str(getattr(cfg, "api_key", "") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def probe_endpoint(base_url: str, timeout: float = ENDPOINT_PROBE_TIMEOUT,
                   *, headers: dict | None = None) -> dict:
    """Bounded single-request reachability probe for a configured endpoint.

    Returns ``{"reachable", "status", "models", "reason", "elapsed",
    "base_url"}``. A refused/blackholed port fails within ``timeout`` (never
    the 600s model timeout); an HTTP error status still counts as reachable so
    the caller can surface the server's own auth/HTTP diagnostic. Testable by
    monkeypatching this function or ``urllib.request.urlopen``.
    """
    started = time.monotonic()
    raw = str(base_url or "").strip()
    out = {
        "reachable": False,
        "status": None,
        "auth_required": False,
        "models": [],
        "reason": "",
        "elapsed": 0.0,
        "base_url": raw,
    }
    if not raw:
        out["reason"] = "no base_url configured"
        return out
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        out["reason"] = f"invalid endpoint URL {raw!r}"
        return out
    url = raw.rstrip("/") + "/models"
    req = urllib.request.Request(url, method="GET")
    for key, value in (headers or _probe_headers()).items():
        req.add_header(str(key), str(value))
    try:
        with urllib.request.urlopen(req, timeout=max(0.05, float(timeout))) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(1_048_576)
        out["reachable"] = True
        out["status"] = status
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            payload = {}
        entries = []
        if isinstance(payload, dict):
            entries = payload.get("data") or payload.get("models") or []
        elif isinstance(payload, list):
            entries = payload
        for entry in entries or ():
            if not isinstance(entry, dict):
                continue
            mid = entry.get("id") or entry.get("name") or entry.get("model")
            if mid:
                out["models"].append(str(mid))
    except urllib.error.HTTPError as exc:
        out["reachable"] = True
        out["status"] = int(getattr(exc, "code", 0) or 0)
        out["auth_required"] = out["status"] in (401, 403)
        out["reason"] = f"HTTP {out['status']}"
        try:
            exc.close()
        except Exception:
            pass
    except (TimeoutError, socket.timeout):
        out["reason"] = f"timed out after {float(timeout):g}s"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)) or \
                "timed out" in str(reason).lower():
            out["reason"] = f"timed out after {float(timeout):g}s"
        elif isinstance(reason, ConnectionRefusedError) or \
                "connection refused" in str(reason).lower():
            out["reason"] = "connection refused"
        else:
            out["reason"] = str(reason) or "connection failed"
    except OSError as exc:
        out["reason"] = str(exc) or "connection failed"
    out["elapsed"] = round(max(0.0, time.monotonic() - started), 3)
    return out


def discover_local_servers(*, ports=LOCAL_RUNTIME_PORTS,
                           timeout: float = LOCAL_SCAN_TIMEOUT,
                           budget: float = LOCAL_SCAN_BUDGET) -> list[dict]:
    """Probe the standard local runtime ports for live OpenAI-compatible servers.

    Bounded by ``budget`` and mockable through ``pedacito.discovery``; never
    raises (a scan failure is reported as an empty list).
    """
    try:
        from . import discovery
        kwargs = {
            "timeout": max(0.05, float(timeout)),
            "ports": tuple(ports),
            "budget": max(0.05, float(budget)),
        }
        try:
            found = discovery.discover_servers(**kwargs)
        except TypeError:
            try:
                found = discovery.discover_servers(
                    timeout=kwargs["timeout"], ports=kwargs["ports"])
            except TypeError:
                try:
                    found = discovery.discover_servers(
                        timeout=kwargs["timeout"])
                except TypeError:
                    found = discovery.discover_servers()
    except Exception:
        return []
    out: list[dict] = []
    for item in found or ():
        if isinstance(item, dict):
            label = str(item.get("label") or "OpenAI-compatible")
            base_url = str(item.get("base_url") or item.get("url") or "")
            models = list(item.get("models") or ())
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            label = str(item[0] or "OpenAI-compatible")
            base_url = str(item[1] or "")
            models = list(item[2]) if len(item) > 2 and item[2] else []
        else:
            continue
        if not base_url:
            continue
        out.append({
            "label": label,
            "base_url": base_url,
            "models": [str(m) for m in models if str(m).strip()],
        })
    return out


def auth_gated_endpoint_notice(probe, servers, *,
                               configured_url: str = "") -> str:
    """A clean non-fatal notice when the configured endpoint returned HTTP
    401/403 (e.g. auth-gated LM Studio) while another local server is healthy.

    Returns "" when the probe is not auth-gated or no healthy alternative
    server answered -- genuine failures stay fatal.
    """
    if not isinstance(probe, dict):
        return ""
    status = probe.get("status")
    if not (probe.get("auth_required") or status in (401, 403)):
        return ""
    configured_url = configured_url or str(probe.get("base_url") or "")
    healthy = []
    for srv in servers or ():
        if isinstance(srv, dict):
            label = str(srv.get("label") or "OpenAI-compatible")
            base = str(srv.get("base_url") or "")
            models = list(srv.get("models") or ())
        elif isinstance(srv, (tuple, list)) and len(srv) >= 2:
            label = str(srv[0] or "OpenAI-compatible")
            base = str(srv[1] or "")
            models = list(srv[2]) if len(srv) > 2 and srv[2] else []
        else:
            continue
        if not base:
            continue
        try:
            from . import discovery
            if configured_url and discovery.normalize_url(
                    base) == discovery.normalize_url(configured_url):
                continue
        except Exception:
            pass
        healthy.append({"label": label, "base_url": base, "models": models})
    if not healthy:
        return ""
    first = healthy[0]
    models = ", ".join(first["models"][:4]) or "(models not listed)"
    return (
        f"NOTICE: configured endpoint {configured_url or '(default)'} "
        f"requires authentication (HTTP {status or 401}, e.g. auth-gated "
        f"LM Studio) -- continuing as a non-fatal notice because "
        f"{first['label']} is healthy at {first['base_url']} ({models}).")


def _runtime_for_server_label(label: str) -> str:
    low = str(label or "").strip().lower()
    if "ollama" in low:
        return "ollama"
    if "lemonade" in low or "lemond" in low:
        return "lemonade"
    if "lm studio" in low or "lmstudio" in low:
        return "lmstudio"
    if "llama" in low:
        return "llama.cpp"
    return ""


def format_local_server_guide(servers, *, configured_url: str = "",
                              model: str = "", vram_gb: float | None = None
                              ) -> str:
    """Actionable next-step text for a failed doctor probe plus local scan."""
    lines: list[str] = []
    normalized: list[dict] = []
    for srv in servers or ():
        if isinstance(srv, dict):
            normalized.append(srv)
        elif isinstance(srv, (tuple, list)) and len(srv) >= 2:
            normalized.append({
                "label": str(srv[0] or "OpenAI-compatible"),
                "base_url": str(srv[1] or ""),
                "models": [str(m) for m in (srv[2] if len(srv) > 2 and srv[2]
                                            else ()) if str(m).strip()],
            })
    servers = normalized
    if servers:
        lines.append("Reachable local model server(s) found:")
        for srv in servers:
            label = str(srv.get("label") or "OpenAI-compatible")
            url = str(srv.get("base_url") or "")
            models = [str(m) for m in (srv.get("models") or ()) if str(m).strip()]
            summary = ""
            if models:
                shown = ", ".join(models[:4])
                if len(models) > 4:
                    shown += f", ... (+{len(models) - 4} more)"
                summary = f"  models: {shown}"
            lines.append(f"  - {label}: {url}{summary}")
        first = servers[0]
        first_models = [str(m) for m in (first.get("models") or ())
                        if str(m).strip()]
        runtime = _runtime_for_server_label(first.get("label", ""))
        chosen = str(model or "").strip()
        if chosen and first_models and chosen not in first_models:
            # Do not recommend the dead config's placeholder/model id; pick
            # what the live server actually advertises.
            chosen = ""
        if not chosen and first_models:
            try:
                from . import setup_wizard
                chosen = setup_wizard.pick_fit_model(
                    first_models, vram_gb=vram_gb or 8)
            except Exception:
                chosen = first_models[0]
        cmd = "pdc setup --yes"
        if runtime:
            cmd += f" --runtime {runtime}"
        if chosen:
            cmd += f" --model {shlex.quote(chosen)}"
        lines.append(f"Next: {cmd}")
        lines.append(
            f"  or point base_url/model in your config at {first.get('base_url')} "
            "and re-run `pdc config --check`.")
        if configured_url:
            lines.append(
                f"  (configured endpoint {configured_url} needs attention; "
                "the local server above is live now.)")
    else:
        ports = ", ".join(str(p) for p in LOCAL_RUNTIME_PORTS)
        lines.append(
            f"No local model server answered on standard ports ({ports}: "
            "11434 Ollama/Lemonade, 1234 LM Studio, 8080/8000 llama.cpp).")
        lines.append(
            "Next: start a local runtime (LM Studio, Ollama, Lemonade or "
            "llama.cpp), run `pdc setup` for per-OS installation guidance, "
            "or set base_url/model in your config and re-run "
            "`pdc config --check`.")
    return "\n".join(lines)


def check_server_reachability(scan) -> list[dict]:
    """Offline recovery guidance from a discovery scan (WP-9317 P1 slice
    17B). `scan` is a `discovery.scan_servers` result; every unreachable and
    no-answer candidate becomes a finding with the recovery step. An absent
    scan is the caller's choice to skip (run_checks reports it under
    `skipped`), not a failure."""
    out: list[dict] = []
    if not isinstance(scan, dict):
        return out
    for root in scan.get("unreachable") or ():
        out.append(_finding(
            "server_reachability", f"server:{root}", "warning", root,
            f"nothing is listening at {root}",
            {"root": root, "status": "unreachable"},
            "start the server (or fix its port), then re-run the scan to "
            "confirm recovery; if no server is installed, run `pdc setup` "
            "for per-OS installation steps with download/disk estimates, or "
            "use the manual/offline path"))
    for root in scan.get("no_answer") or ():
        out.append(_finding(
            "server_reachability", f"server:{root}", "warning", root,
            f"{root} is listening but no known endpoint answered",
            {"root": root, "status": "no-answer"},
            "the server may be down or unrecognized; open it in a browser "
            "or check its logs, then re-run the scan; `pdc doctor` includes "
            "installation and manual/offline guidance if you need a "
            "different server"))
    auth_required = list(scan.get("auth_required") or ())
    if not auth_required:
        for cand in scan.get("candidates") or ():
            if isinstance(cand, dict) and cand.get("status") == "auth-required":
                auth_required.append(str(cand.get("root") or ""))
    for root in dict.fromkeys(r for r in auth_required if r):
        out.append(_finding(
            "server_reachability", f"server:{root}", "info", root,
            f"{root} requires authentication (HTTP 401/403); treated as a "
            "non-fatal notice.",
            {"root": root, "status": "auth-required", "auth_required": True},
            "point base_url/api_key at a healthy local server (e.g. Lemonade "
            "on 11434) or configure the runtime's token; then re-run `pdc "
            "doctor`."))
    return out


# ------------------------------------------------------------ profile safety

def check_profile_safety(bodies) -> list[dict]:
    """Re-audit of profile bodies that still carry denied keys or private
    paths (WP-9317 P1 slice 17B). Imported profiles go through
    `profiles.import_profiles`, which strips all of it via
    `profiles.audit_profile_body`; a body that still carries any of it here
    did not come through the sanitizer, so it is an error, not a warning."""
    from . import profiles
    out: list[dict] = []
    for name in sorted(bodies or {}):
        notes = profiles.audit_profile_body(name, bodies[name])
        if not notes:
            continue
        out.append(_finding(
            "profile_safety", f"safety:{name}", "error", name,
            f"profile '{name}' carries settings an imported profile must "
            "never have: " + "; ".join(notes),
            {"profile": name, "notes": notes},
            "re-import the profile through `profiles.import_profiles` so "
            "the dangerous keys are stripped"))
    return out


# ------------------------------------------------------------ setup / onboarding

def _local_profile_bodies(bodies) -> dict:
    from . import config as config_mod
    out = {}
    for name, body in (bodies or {}).items():
        if not isinstance(body, dict):
            continue
        base_url = str(body.get("base_url") or "")
        provider = str(body.get("provider") or "")
        if base_url and config_mod._endpoint_is_local(base_url, provider):
            out[name] = body
    return out


def _hardware_dict_for_advice(hardware=None, *, os_name=None) -> dict:
    if hardware is None:
        return {
            "os_name": str(os_name or "unknown"),
            "arch": "unknown", "ram_gb": 0.0, "vram_gb": None,
            "vram_source": "unknown", "disk_free_gb": 0.0,
            "runtimes": [], "running_servers": [],
        }
    if isinstance(hardware, dict):
        return dict(hardware)
    out = {}
    for name in ("os_name", "arch", "ram_gb", "vram_gb", "vram_source",
                 "disk_free_gb", "runtimes", "running_servers"):
        out[name] = getattr(hardware, name, None)
    if not out.get("os_name") and os_name:
        out["os_name"] = str(os_name)
    return out


def setup_advice(cfg=None, *, bodies=None, scan=None, rows=None, cards=None,
                 hardware=None, installed_models=(), lan_consent=None,
                 offline=None, practice=None, os_name=None) -> dict:
    """One deterministic onboarding plan for the doctor report (WP-9502).

    Folds discovery reachability, hardware/installed models and the setup
    recommendation into one explained next step: the single recommended
    configuration, its speed/quality alternatives, per-OS installation guidance
    with download/disk estimates, explicit LAN consent state, and the
    preserved manual/offline path. Pure over its inputs (no probing here)."""
    from . import setup_wizard
    if bodies is None:
        bodies = dict(getattr(cfg, "profiles", None) or {}) \
            if cfg is not None else {}
    hw = _hardware_dict_for_advice(hardware, os_name=os_name)
    servers = []
    if isinstance(scan, dict):
        servers = list(scan.get("servers") or ())
    lan_info = None
    if isinstance(scan, dict) and isinstance(scan.get("lan"), dict):
        lan_info = dict(scan["lan"])
    elif lan_consent is not None:
        lan_info = {"consent": bool(lan_consent), "scanned": [],
                    "skipped": [], "hosts": []}
    plan = setup_wizard.recommend_configuration(
        hw, installed_models=installed_models,
        reachable_servers=servers,
        disk_free_gb=hw.get("disk_free_gb"))
    rec = plan.get("recommended") or {}
    os_label = setup_wizard._normalize_os_name(hw.get("os_name"))
    installation = setup_wizard.installation_guidance(
        os_label, rec=rec, runtime=rec.get("runtime", ""),
        model=rec.get("model_id", ""), tier=rec.get("tier", ""),
        disk_free_gb=hw.get("disk_free_gb"))
    local_bodies = _local_profile_bodies(bodies)
    has_server = bool(servers)
    install_required = not has_server and not local_bodies
    installation["required"] = install_required
    manual = setup_wizard.manual_setup_path(
        os_label, rec=rec, offline_dir=offline)
    offline_guidance = {
        "bundle_dir": str(offline) if offline else "",
        "offline": bool(offline),
        "deterministic": True,
        "network_calls": 0,
        "steps": list(manual.get("offline_steps") or ()),
        "commands": list(manual.get("offline_commands") or ()),
        "model_weights_bundled": False,
    }
    disk_ok = plan.get("disk_ok")
    lan_skipped = list((lan_info or {}).get("skipped") or ())
    blocked_reasons: list[str] = []
    if install_required:
        blocked_reasons.append("no reachable local model server is configured")
    if disk_ok is False:
        blocked_reasons.append("insufficient disk for the recommended model")
    if isinstance(practice, dict) and practice and not practice.get("ok") \
            and not practice.get("skipped"):
        blocked_reasons.append(
            "practice edit/test/undo failed: "
            + str(practice.get("error")
                  or practice.get("next_action") or "see result"))
    next_action = str(plan.get("next_action") or "")
    if install_required:
        cmds = [step.get("command") for step in installation.get("steps") or ()
                if step.get("command")]
        first_cmd = cmds[0] if cmds else ""
        installed_rec = bool(
            rec.get("installed_locally") or rec.get("installed")
            or rec.get("source") in ("installed_model", "reachable_server"))
        size_note = (
            "Already installed locally, no model download; "
            if installed_rec else
            f"download ~{installation.get('download_gb', 0):.2f} GB, ")
        next_action = (
            f"Install {rec.get('runtime', 'a local runtime')} for {os_label}"
            + (f" (`{first_cmd}`)" if first_cmd else "")
            + f", then run `pdc setup --yes`; or follow the manual/offline "
              f"path in the doctor evidence ({size_note}disk ~"
              f"{installation.get('disk_gb', 0):.2f} GB)."
        )
        if lan_skipped and not (lan_info or {}).get("consent"):
            next_action += (
                " If the server is on your LAN, re-run with explicit LAN "
                "consent (`pdc setup --lan`)."
            )
    elif lan_skipped and not (lan_info or {}).get("consent") and not has_server:
        next_action = (
            "No local server answered. LAN candidates were skipped: re-run "
            "with explicit LAN consent only if you trust the local network, "
            "or use the installation/manual path."
        )
    if disk_ok is False and plan.get("next_action"):
        next_action = str(plan["next_action"])
    if isinstance(practice, dict) and practice and not practice.get("ok") \
            and practice.get("next_action"):
        next_action = str(practice["next_action"])
    return {
        "version": 1,
        "hardware": hw,
        "recommendation": rec,
        "alternatives": list(plan.get("alternatives") or ()),
        "explanation": str(plan.get("explanation") or ""),
        "installation": installation,
        "manual": manual,
        "offline": offline_guidance,
        "lan": lan_info or {
            "consent": bool(lan_consent),
            "scanned": [],
            "skipped": [],
            "hosts": [],
        },
        "practice": dict(practice) if isinstance(practice, dict) else None,
        "blocked": bool(blocked_reasons),
        "blocked_reasons": blocked_reasons,
        "next_action": next_action,
    }


def check_setup_recommendation(cfg=None, *, bodies=None, scan=None,
                               hardware=None, installed_models=(),
                               lan_consent=None, offline=None, practice=None,
                               advice=None) -> list[dict]:
    """Explainable onboarding findings: no-server install guidance, explicit
    LAN consent, insufficient disk, and practice-task blockers (WP-9502)."""
    if bodies is None:
        bodies = dict(getattr(cfg, "profiles", None) or {}) \
            if cfg is not None else {}
    adv = advice if isinstance(advice, dict) else setup_advice(
        cfg, bodies=bodies, scan=scan, hardware=hardware,
        installed_models=installed_models, lan_consent=lan_consent,
        offline=offline, practice=practice)
    out: list[dict] = []
    servers = list((scan or {}).get("servers") or ()) \
        if isinstance(scan, dict) else []
    local_bodies = _local_profile_bodies(bodies)
    if isinstance(scan, dict) and not servers and not local_bodies:
        rec = adv.get("recommendation") or {}
        inst = adv.get("installation") or {}
        installed_rec = bool(
            rec.get("installed_locally") or rec.get("installed")
            or rec.get("source") in ("installed_model", "reachable_server"))
        size_note = (
            "Already installed locally, no model download; "
            if installed_rec else
            f"download ~{inst.get('download_gb', 0):.2f} GB, ")
        out.append(_finding(
            "setup_recommendation", "setup:no-server", "warning",
            "local-model",
            f"No reachable local model server was found; recommended "
            f"{rec.get('model_id', '?')} on {rec.get('runtime', '?')} "
            f"({size_note}disk ~{inst.get('disk_gb', 0):.2f} GB).",
            {
                "recommended": rec,
                "alternatives": adv.get("alternatives") or [],
                "installation": inst,
                "manual": adv.get("manual") or {},
                "offline": adv.get("offline") or {},
                "lan": adv.get("lan") or {},
                "explanation": adv.get("explanation", ""),
                "next_action": adv.get("next_action", ""),
            },
            str(adv.get("next_action") or
                "Run `pdc setup` for installation guidance.")))
    lan = adv.get("lan") or {}
    skipped = list(lan.get("skipped") or ())
    if isinstance(scan, dict) and skipped and not lan.get("consent"):
        out.append(_finding(
            "setup_recommendation", "setup:lan-consent", "info", "lan",
            f"{len(skipped)} LAN server candidate(s) were skipped without "
            "explicit LAN consent.",
            {"lan": lan, "skipped": skipped, "consent": False,
             "next_action": ("Re-run discovery/setup with explicit LAN "
                             "consent only if the local network is trusted.")},
            "Re-run with explicit LAN consent (`lan_consent=True` / "
            "`pdc setup --lan`) if the model server is on your LAN; "
            "otherwise follow the installation or offline/manual path."))
    if adv.get("recommendation", {}).get("disk_ok") is False:
        rec = adv.get("recommendation") or {}
        out.append(_finding(
            "setup_recommendation", "setup:disk", "warning",
            rec.get("model_id", "local-model"),
            f"Not enough free disk for {rec.get('model_id', 'the model')}: "
            f"{rec.get('disk_free_gb', 0):.1f} GB free, about "
            f"{rec.get('disk_gb', 0):.1f} GB needed.",
            {"recommended": rec, "disk_free_gb": rec.get("disk_free_gb"),
             "disk_estimate_mb": rec.get("disk_estimate_mb"),
             "alternatives": adv.get("alternatives") or []},
            str(rec.get("next_action") or adv.get("next_action")
                or "Free disk space or choose a smaller model.")))
    practice_info = adv.get("practice")
    if isinstance(practice_info, dict) and practice_info \
            and not practice_info.get("ok") \
            and not practice_info.get("skipped"):
        out.append(_finding(
            "setup_recommendation", "setup:practice", "warning",
            "first-edit",
            "The disposable first edit/test/Undo practice did not pass.",
            {"practice": practice_info,
             "next_action": practice_info.get("next_action", "")},
            str(practice_info.get("next_action")
                or "Re-run `pdc setup` with a reliable local model.")))
    return out


# ------------------------------------------------------------ the report

def run_checks(cfg=None, *, rows=None, cards=None, scan=None, bodies=None,
               now=None, hardware=None, installed_models=(),
               lan_consent=None, offline=None, practice=None) -> dict:
    """Run every doctor check over the given inputs (WP-9317 P1 slice 17B).

    Pure: no network, no writes, no rendering. Defaults -- `bodies` from
    `cfg.profiles`, `cards` from the model-card store, `rows` from
    `profiles.list_profiles(cfg)` -- so a caller with a config only gets the
    full battery; every input can be passed explicitly (and should be in
    tests, for hermeticity). `now` (wall clock) is injectable so the report
    is reproducible: the same inputs with the same `now` produce the same
    JSON bytes.

    Returns a report dict with `version`, `now`, `checks`, `skipped`,
    `findings` (sorted by check, id, subject) and a `summary`.
    """
    from . import modelcard, profiles as profiles_mod
    now = time.time() if now is None else float(now)
    if bodies is None:
        bodies = dict(getattr(cfg, "profiles", None) or {}) \
            if cfg is not None else {}
    if cards is None:
        cards = modelcard._load_all()
    if rows is None:
        rows = profiles_mod.list_profiles(cfg) if cfg is not None else []

    findings: list[dict] = []
    findings += check_model_cards(cards, now=now)
    findings += check_chat_templates(bodies)
    findings += check_reasoning_parsers(bodies, rows=rows, cards=cards)
    findings += check_vram_fit(bodies, rows=rows, cfg=cfg)
    findings += check_server_reachability(scan)
    findings += check_profile_safety(bodies)
    advice = setup_advice(
        cfg, bodies=bodies, scan=scan, rows=rows, cards=cards,
        hardware=hardware, installed_models=installed_models,
        lan_consent=lan_consent, offline=offline, practice=practice)
    findings += check_setup_recommendation(
        cfg, bodies=bodies, scan=scan, hardware=hardware,
        installed_models=installed_models, lan_consent=lan_consent,
        offline=offline, practice=practice, advice=advice)
    findings.sort(key=lambda f: (f["check"], f["id"], f["subject"]))

    skipped: list[dict] = []
    if scan is None:
        skipped.append({"check": "server_reachability",
                        "reason": "no discovery scan provided; run "
                                  "`pdc models scan` (or pass a "
                                  "discovery.scan_servers result)"})

    by_severity = {severity: 0 for severity in SEVERITIES}
    by_check = {check: 0 for check in CHECK_IDS}
    for finding in findings:
        by_severity[finding["severity"]] = \
            by_severity.get(finding["severity"], 0) + 1
        by_check[finding["check"]] = by_check.get(finding["check"], 0) + 1
    report = {
        "version": REPORT_VERSION,
        "now": now,
        "checks": list(CHECK_IDS),
        "skipped": skipped,
        "findings": findings,
        "advice": advice,
        "next_action": advice.get("next_action", ""),
        "summary": {
            "findings": len(findings),
            "by_severity": by_severity,
            "by_check": by_check,
            "healthy": not any(f["severity"] in ("error", "warning")
                               for f in findings),
            "blocked": bool(advice.get("blocked")),
        },
    }
    # WP-9805A: expose the shared structured diagnostic record alongside the
    # existing report contract (version/checks/findings/summary unchanged).
    try:
        from . import autopsy as autopsy_mod
        report["diagnostic_record"] = autopsy_mod.diagnostic_record_from_doctor(
            findings, advice, now=now)
    except Exception:
        report["diagnostic_record"] = {}
    return report


def diagnostic_record(report=None, *, cfg=None, root=None, run_id: str = "last",
                      now: float | None = None) -> dict:
    """Return the shared structured diagnostic record for doctor/report.

    Pure/local: no model calls and no network calls. When `report` is a
    `run_checks` result its findings/advice are reused; otherwise a record is
    built from the supplied cfg/root/run.
    """
    from . import autopsy as autopsy_mod
    if isinstance(report, dict) and isinstance(
            report.get("diagnostic_record"), dict) \
            and report["diagnostic_record"].get("schema"):
        return dict(report["diagnostic_record"])
    if isinstance(report, dict):
        return autopsy_mod.diagnostic_record_from_doctor(
            report.get("findings") or [], report.get("advice") or {},
            now=report.get("now") if now is None else now)
    return autopsy_mod.build_diagnostic_record(
        root, run_id, cfg, now=now, include_doctor=cfg is not None)


def report_json(report) -> str:
    """The report as deterministic JSON: sorted keys, stable separators.

    Two reports built from the same inputs (same `now`) are byte-identical,
    so a saved report can be diffed across runs (WP-9317 P1 slice 17B).
    """
    return json.dumps(report, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


# WP-9805A: expose the shared diagnostic record type/taxonomy on the doctor
# surface too, so CLI/GUI/TUI consumers share one contract.
try:
    from . import autopsy as _autopsy_shared
    DiagnosticRecord = _autopsy_shared.DiagnosticRecord
    FAILURE_CLASSES = _autopsy_shared.FAILURE_CLASSES
    DIAGNOSTIC_SCHEMA = _autopsy_shared.DIAGNOSTIC_SCHEMA
except Exception:  # pragma: no cover - defensive import guard
    DiagnosticRecord = dict
    FAILURE_CLASSES = (
        "setup_hardware", "provider_network", "model_output",
        "policy_refusal", "budget", "project_test_failure", "extension",
        "suspected_pedacito_defect", "unknown",
    )
    DIAGNOSTIC_SCHEMA = "pedacito.diagnostic-record/1"
