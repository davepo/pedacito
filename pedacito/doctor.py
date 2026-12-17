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
import time

REPORT_VERSION = 1

SEVERITIES = ("error", "warning", "info")

# The checks this service can run, in report order.
CHECK_IDS = ("model_cards", "chat_templates", "reasoning_parsers",
             "vram_fit", "server_reachability", "profile_safety")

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
            "confirm recovery"))
    for root in scan.get("no_answer") or ():
        out.append(_finding(
            "server_reachability", f"server:{root}", "warning", root,
            f"{root} is listening but no known endpoint answered",
            {"root": root, "status": "no-answer"},
            "the server may be down or unrecognized; open it in a browser "
            "or check its logs, then re-run the scan"))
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


# ------------------------------------------------------------ the report

def run_checks(cfg=None, *, rows=None, cards=None, scan=None, bodies=None,
               now=None) -> dict:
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
    return {
        "version": REPORT_VERSION,
        "now": now,
        "checks": list(CHECK_IDS),
        "skipped": skipped,
        "findings": findings,
        "summary": {
            "findings": len(findings),
            "by_severity": by_severity,
            "by_check": by_check,
            "healthy": not any(f["severity"] in ("error", "warning")
                               for f in findings),
        },
    }


def report_json(report) -> str:
    """The report as deterministic JSON: sorted keys, stable separators.

    Two reports built from the same inputs (same `now`) are byte-identical,
    so a saved report can be diffed across runs (WP-9317 P1 slice 17B).
    """
    return json.dumps(report, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)