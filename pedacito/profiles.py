"""Profile listing, scoring, and role recommendations.

`pedacito profiles` renders one table that the `config` command and the chat
`/profiles` command also use, so the three listings agree. It reads the model
cards (`pedacito calibrate`) and reports each profile's harness-fit as
mean +- spread with a confidence marker, its generation speed, the context
that fits its VRAM, and its card status. Role recommendations follow the B4
rules and are suggestions only -- nothing is written until the user confirms.
"""

from __future__ import annotations

import time

from . import i18n, modelcard

# The roles the planner can route to another profile (plus the worker, which
# is the top-level `default_profile` key).
_SPECIALIST_ROLES = ("escalate", "verifier", "planner", "summarizer")
_WORKER_MIN_CONTEXT = 16_384      # fit context floor for a worker
_WORKER_MIN_TOK_S = 15.0          # generation-speed floor for a worker
_SUMMARIZER_MIN_FIT = 0.55
_ESCALATE_MIN_GAIN = 0.1          # how much a specialist must beat the worker
_LOW_CONFIDENCE = "low confidence: run `calibrate --recalibrate`"


def _cards() -> dict:
    return modelcard._load_all()


def _spread(measured: dict) -> float | None:
    sds = [v for k, v in measured.items()
           if k.endswith("_sd") and isinstance(v, (int, float))]
    return max(sds) if sds else None


def _int_or_zero(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _card_warnings(card: dict | None) -> list[str]:
    """C1-F16: the high-signal calibration warnings saved on a model card.

    Cards persist calibration findings in ``notes`` with a ``WARNING:``
    prefix (e.g. a server context window too small for a thinking model);
    an explicit ``warnings`` list is also honoured so future card shapes do
    not need a profile change. Returns compact, de-duplicated text.
    """
    if not isinstance(card, dict):
        return []
    out: list[str] = []
    raw = card.get("warnings")
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, (list, tuple)):
        for item in raw:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
    for note in card.get("notes") or ():
        text = str(note or "").strip()
        if text.upper().startswith("WARNING:") and text not in out:
            out.append(text)
    return out


def _compact_warning(text: str, limit: int = 160) -> str:
    """One-line profile-table warning: drop the prefix, clip the tail."""
    text = " ".join(str(text or "").split())
    if text.upper().startswith("WARNING:"):
        text = text[len("WARNING:"):].strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def _gb_to_bytes(value) -> int:
    """Bytes for a GB/GiB figure written by a scan/profile ("18.2", "18.2 GB")."""
    try:
        text = str(value or "").strip().split()[0]
        gb = float(text)
    except (TypeError, ValueError, IndexError):
        return 0
    return int(gb * (1024 ** 3)) if gb > 0 else 0


def _profile_size_bytes(body: dict, card: dict | None = None) -> int:
    """The model's weight size: calibrated card first, then the profile.

    A calibrated card records ``measured.size_bytes`` (and older/imported
    cards may carry it at the top level); an imported or scanned profile can
    carry ``model_size_bytes`` / ``size_bytes`` itself, or the ``size_gb``
    figure `models scan` writes. CFG-01/CFG-04: without this the tier lookup
    only sees the profile body and a model id with no ``*B*`` token
    (``Inkling-2-Mini``) resolves to no tier at all.
    """
    if isinstance(card, dict):
        measured = card.get("measured") or {}
        info = card.get("info") or {}
        for value in (measured.get("size_bytes"), card.get("size_bytes"),
                      info.get("size_bytes")):
            size = _int_or_zero(value)
            if size > 0:
                return size
    for key in ("model_size_bytes", "size_bytes"):
        size = _int_or_zero(body.get(key))
        if size > 0:
            return size
    for key in ("model_size_gb", "size_gb", "size_gib"):
        size = _gb_to_bytes(body.get(key))
        if size > 0:
            return size
    return 0


def _resolved_context_tokens(body: dict, card: dict | None, cfg) -> int | None:
    """The resolved context window for a profile row (H5-03): the card's
    measured/choice window first, then the profile's own pin -- so the context
    column never shows '-' when the card or the profile actually knows the
    window. `cfg` is accepted for symmetry but NOT consulted: its
    `context_tokens` is the ACTIVE profile's resolved value, which would
    mislabel every other row."""
    if isinstance(card, dict):
        measured = card.get("measured") or {}
        choices = card.get("choices") or {}
        for value in (choices.get("context_tokens"),
                      measured.get("context_length"),
                      measured.get("context_tokens")):
            n = _int_or_zero(value)
            if n > 0:
                return n
    n = _int_or_zero(body.get("context_tokens"))
    return n or None


def _tier_body(body: dict, size_bytes: int) -> dict:
    """The profile body plus a card-derived size for `_guess_tier`."""
    if size_bytes <= 0:
        return body
    if _int_or_zero(body.get("model_size_bytes")) > 0 \
            or _int_or_zero(body.get("size_bytes")) > 0:
        return body
    # `_guess_tier` reads model_size_bytes/size_bytes only; a body that kept
    # only the scan's `size_gb` gets the byte count added for the lookup.
    sized = dict(body)
    sized["size_bytes"] = size_bytes
    return sized


def list_profiles(cfg) -> list[dict]:
    """One record per profile, in config order: identity plus the card-derived
    score. The card is matched on (base_url, model), exactly as `calibrate`
    keys it.

    CFG-03: an image-generator profile has no text harness score or text tier.
    It is tagged ``is_image``, its tier reads ``image`` and its ``fit`` stays
    ``None`` so it never enters the text-LLM ranking as a bogus 10.00.
    """
    from . import imagegen
    from . import roles
    from .config import _guess_tier, hardware_context_tokens
    from .evalrun import eval_reports as _eval_reports

    cards = _cards()
    reports = _eval_reports()
    out: list[dict] = []
    for name, body in cfg.profiles.items():
        model = body.get("model") or cfg.model
        base_url = body.get("base_url") or cfg.base_url
        key = f"{(base_url or '').rstrip('/')}|{model}"
        rep = reports.get(key) if model else None
        card = cards.get(key) if model else None
        size_bytes = _profile_size_bytes(body, card)
        try:
            is_image = bool(imagegen.profile_is_image_model(cfg, name))
        except Exception:
            is_image = False
        # CFG-01: prefer the tier `calibrate` inferred from the file size
        # (persisted on the card), else let `_guess_tier` use that same size.
        card_tier = ""
        if isinstance(card, dict):
            card_tier = str((card.get("measured") or {}).get(
                "inferred_tier") or "")
        rec = {
            "name": name,
            "model": model,
            "server": base_url,
            "tier": ("image" if is_image else
                     (body.get("tier") or card_tier
                      or _guess_tier(name, _tier_body(body, size_bytes)) or "")),
            "active": name == cfg.active_profile,
            "specialties": roles.specialties_for(cfg, name),
            # Badge metadata: endpoint-based hosted-ness (routing's rule,
            # not the name-heuristic tier) plus the raw card's calibration
            # stamp, so an expired card still reads as stale, not absent.
            "is_hosted": roles.profile_is_hosted(cfg, name),
            "is_image": is_image,
        }
        rec["eval"] = (rep.get("summary") or {}).get("pass_rate") \
            if isinstance(rep, dict) else None
        if isinstance(card, dict):
            measured = card.get("measured") or {}
            # CFG-03: an image card's "overall" is an image-quality score, not
            # a text harness fit; it must not surface as 10.00 in the ranking.
            rec["fit"] = None if is_image else measured.get("overall")
            rec["spread"] = None if is_image else _spread(measured)
            rec["tok_per_s"] = None if is_image else measured.get("tok_per_s")
            rec["repeats"] = card.get("repeats", 1)
            rec["size_bytes"] = size_bytes or None
            age = (time.time() - float(card.get("ts", 0))) / 86400
            rec["age_days"] = age
            if card.get("version") != modelcard.CARD_VERSION:
                rec["status"] = "re-calibrate"
            elif age > modelcard.CARD_TTL_DAYS:
                rec["status"] = "stale"
            else:
                rec["status"] = "ok"
        else:
            rec["fit"] = None
            rec["spread"] = None
            rec["tok_per_s"] = None
            rec["repeats"] = None
            rec["size_bytes"] = size_bytes or None
            rec["age_days"] = None
            rec["status"] = "uncalibrated"
        rec.update(modelcard.card_meta(card if isinstance(card, dict) else None))
        # C1-F16: surface calibration warnings (a too-small server context,
        # a pinned window mismatch...) beside the row instead of hiding them
        # in `pedacito config`'s card block.
        rec["warnings"] = _card_warnings(card if isinstance(card, dict) else None)
        if rec["status"] == "ok" and rec.get("calibrated_stale"):
            rec["status"] = "stale"
        # Open-ended band + MoE total/active separation (tiers.py).
        try:
            from types import SimpleNamespace
            from . import tiers
            probe = SimpleNamespace(
                model=model, base_url=base_url,
                provider=body.get("provider", ""),
                active_tier=body.get("tier", ""),
                model_params_b=body.get("model_params_b", 0) or 0,
                model_active_params_b=body.get("model_active_params_b", 0) or 0,
                model_arch=body.get("model_arch", ""),
                context_tokens=body.get("context_tokens", 8192) or 8192,
                _hosted_server=False, json_mode="schema",
            )
            band = tiers.resolve_model_band(
                probe, card=card if isinstance(card, dict) else None)
            rec["band"] = band.band
            rec["total_params_b"] = band.total_params_b
            rec["active_params_b"] = band.active_params_b
        except Exception:
            rec["band"] = ""
            rec["total_params_b"] = 0.0
            rec["active_params_b"] = 0.0
        vram = body.get("vram_gb", getattr(cfg, "vram_gb", 0))
        local = rec["tier"] != "hosted"
        ctx_fallback = _resolved_context_tokens(body, card, cfg)
        if rec["size_bytes"] and vram and local:
            # WP-8106: pass the K/V cache hints into the estimate so the
            # profile listing matches auto_fit and profiler.py (a quantized
            # cache fits more context than the f16 default assumes).
            kq = body.get("k_cache_quant",
                          getattr(cfg, "k_cache_quant", "")) or ""
            vq = body.get("v_cache_quant",
                          getattr(cfg, "v_cache_quant", "")) or ""
            kvbt = body.get("kv_cache_bytes_per_token",
                            getattr(cfg, "kv_cache_bytes_per_token", 0)) or 0
            rec["context_fits"] = (
                hardware_context_tokens(
                    int(vram), int(rec["size_bytes"]),
                    str(kq), str(vq), int(kvbt))
                or ctx_fallback)
        elif local:
            # VRAM is 0 / unset: fall back to the profile's declared context
            # (or the card's measured/choice window) so a local/LAN profile
            # still shows a context that fits instead of a blank cell.
            ctx = None
            if isinstance(card, dict):
                measured = card.get("measured") or {}
                choices = card.get("choices") or {}
                ctx = (body.get("context_tokens")
                       or choices.get("context_tokens")
                       or measured.get("context_length"))
            else:
                ctx = body.get("context_tokens")
            try:
                ctx = int(ctx) if ctx is not None else None
            except (TypeError, ValueError):
                ctx = None
            rec["context_fits"] = ctx or ctx_fallback
        else:
            # H5-03: even a hosted (or otherwise out-of-band) profile shows the
            # resolved context when its card or profile pin names one.
            rec["context_fits"] = ctx_fallback
        # WP-9317 P1: a data-only compatibility fingerprint for the row, so a
        # saved role recommendation can be re-validated later with
        # `inference_opt.recommendation_status` -- a model or template change
        # behind the same endpoint flips the digest and invalidates it.
        try:
            from types import SimpleNamespace
            from . import inference_opt
            row_probe = SimpleNamespace(
                base_url=base_url,
                model=model,
                model_quant=body.get(
                    "model_quant", getattr(cfg, "model_quant", "") or ""),
                server_kind=body.get(
                    "server_kind", getattr(cfg, "server_kind", "") or ""),
                chat_template=body.get(
                    "chat_template", getattr(cfg, "chat_template", "") or ""),
                template=body.get("template", "") or "",
                context_tokens=body.get(
                    "context_tokens", getattr(cfg, "context_tokens", 0) or 0),
                vram_gb=vram,
                model_size_bytes=size_bytes,
                k_cache_quant=body.get(
                    "k_cache_quant", getattr(cfg, "k_cache_quant", "") or ""),
                v_cache_quant=body.get(
                    "v_cache_quant", getattr(cfg, "v_cache_quant", "") or ""),
                kv_cache_bytes_per_token=body.get(
                    "kv_cache_bytes_per_token",
                    getattr(cfg, "kv_cache_bytes_per_token", 0) or 0),
            )
            rec["compat"] = inference_opt.compatibility_diagnostics(
                row_probe,
                card=card if isinstance(card, dict) else None)
        except Exception:
            rec["compat"] = {}
        out.append(rec)
    return out


def _is_local(rec: dict) -> bool:
    return rec.get("tier") != "hosted"


def _score(rec: dict):
    """The ranking score: the eval pass rate when a report exists, else the
    card's overall harness-fit. Eval evidence is the strongest signal.

    CFG-03: an image-generator profile has no text harness fit, so it never
    enters the text-LLM ranking (its card score is on another scale)."""
    if rec.get("is_image"):
        return None
    if rec.get("eval") is not None:
        return rec["eval"]
    return rec.get("fit")


def _confidence(rec: dict) -> str:
    if (rec.get("repeats") or 0) <= 1 or (rec.get("spread") or 0.0) > 0.1:
        return _LOW_CONFIDENCE
    return ""


def _arch_family(rec: dict) -> str:
    """The model card's `choices.arch_family` for a profile record, or ''."""
    return str((rec.get("card_choices") or {}).get("arch_family") or "")


def recommend(profiles: list[dict]) -> dict:
    """Role -> {"name", "reason"} following the B4 rules, or None when no
    profile clears the rule. Suggestions only; `apply_roles` writes them."""
    recs: dict = {"default_profile": None, "escalate": None, "verifier": None,
                  "planner": None, "summarizer": None}

    # Worker: highest score among local profiles with context that fits
    # >= 16k and a generation speed above the floor.
    local = [p for p in profiles if _is_local(p) and _score(p) is not None]
    worker = None
    for p in local:
        if (p.get("context_fits") or 0) < _WORKER_MIN_CONTEXT:
            continue
        if (p.get("tok_per_s") or 0.0) < _WORKER_MIN_TOK_S:
            continue
        if worker is None or _score(p) > _score(worker):
            worker = p
    if worker is None:
        recs["default_profile"] = {
            "reason": "no local profile fits >= 16k context and generates "
                      "over 15 tok/s; run `calibrate` to fill in the scores"}
    else:
        recs["default_profile"] = {
            "name": worker["name"],
            "reason": f"highest score ({_score(worker):.2f}) among local "
                      f"profiles that fit the context and speed floors"}

    # Specialists: highest score overall (local or hosted), different from the
    # worker, only when it beats the worker by the gain floor; speed breaks
    # ties. For the second-opinion / recovery roles (escalate/verifier/
    # planner) a candidate whose model card names a DIFFERENT `arch_family`
    # (Qwen worker + Gemma/Mistral verifier) is preferred over a same-family
    # one, reducing correlated failure modes. The same profile is picked for
    # escalate/verifier/planner.
    scored = [p for p in profiles if _score(p) is not None
              and (worker is None or p["name"] != worker["name"])]
    eligible = ([p for p in scored
                 if _score(p) + 1e-9 >= _score(worker) + _ESCALATE_MIN_GAIN]
                if worker is not None else scored)
    specialist = None
    family_note = ""
    if eligible:
        worker_family = _arch_family(worker) if worker is not None else ""
        diff = [p for p in eligible
                if worker_family and _arch_family(p)
                and _arch_family(p) != worker_family]
        pick = max(diff, key=lambda p: (_score(p), p.get("tok_per_s") or 0.0)) \
            if diff else max(eligible, key=lambda p: (_score(p),
                                                      p.get("tok_per_s") or 0.0))
        specialist = pick
        if diff and pick in diff:
            family_note = (f" (different architecture family "
                           f"'{_arch_family(pick)}' vs the worker's "
                           f"'{worker_family}', to de-correlate failures)")
    if worker is not None and specialist is not None:
        for role in ("escalate", "verifier", "planner"):
            recs[role] = {
                "name": specialist["name"],
                "reason": f"highest score ({_score(specialist):.2f}) "
                          f"that beats the worker by >= 0.1{family_note}"}
    else:
        for role in ("escalate", "verifier", "planner"):
            recs[role] = {
                "reason": "no profile beats the worker by >= 0.1 (evidence-"
                          "gated, like items 1.1 and P1b)"}

    # Summarizer: fastest profile with score >= 0.55.
    fast = [p for p in profiles
            if (_score(p) or 0.0) >= _SUMMARIZER_MIN_FIT
            and p.get("tok_per_s") is not None]
    if fast:
        pick = max(fast, key=lambda p: p["tok_per_s"])
        recs["summarizer"] = {
            "name": pick["name"],
            "reason": f"fastest ({pick['tok_per_s']:.0f} tok/s) with "
                      f"score >= 0.55"}
    else:
        recs["summarizer"] = {
            "reason": "no profile has score >= 0.55 with a measured "
                      "speed; run `calibrate`"}

    # Confidence markers ride on the reason.
    for role, rec in recs.items():
        if not rec or not rec.get("name"):
            continue
        conf = _confidence(next(p for p in profiles if p["name"] == rec["name"]))
        if conf:
            rec["reason"] += f" -- {conf}"

    # WP-9317 P1: the picked profile's compatibility digest rides on the
    # recommendation, so a later `recommendation_status` call can invalidate
    # it when the model or template behind the same endpoint changed.
    for role, rec in recs.items():
        if not rec or not rec.get("name"):
            continue
        row = next((p for p in profiles if p.get("name") == rec["name"]), None)
        digest = str(((row or {}).get("compat") or {}).get("digest") or "")
        if digest:
            rec["compat_digest"] = digest
    return recs


def apply_roles(text: str, recs: dict) -> str:
    """Return `text` with `roles = {...}` written from the recommendations.
    Only the specialist/summarizer roles are written; the worker is the
    top-level `default_profile` and stays the user's call."""
    from .config_editor import set_values
    roles = {role: rec["name"] for role, rec in recs.items()
             if role in _SPECIALIST_ROLES and rec and rec.get("name")}
    if not roles:
        return text
    return set_values(text, {"roles": roles})


def render(profiles: list[dict], recommend_rows=None) -> str:
    """The shared table. `recommend_rows` is `recommend(profiles)` when the
    caller wants the per-role suggestions appended."""
    header = tuple(i18n.t(f"profiles.col.{key}") for key in (
        "name", "model", "tier", "specialties", "harness_fit", "eval",
        "tok_s", "context", "status"))
    rows = []
    warning_rows: list[tuple[str, list[str]]] = []
    for p in profiles:
        if p.get("is_image"):
            # CFG-03: an image profile's card score is not a harness fit.
            fit = "n/a"
        else:
            fit = f"{p['fit']:.2f}" if p.get("fit") is not None else "-"
            if p.get("spread"):
                fit += f" +-{p['spread']:.2f}"
        ev = f"{p['eval']:.0%}" if p.get("eval") is not None else "-"
        tok = f"{p['tok_per_s']:.0f}" if p.get("tok_per_s") is not None else "-"
        ctx = (f"{p['context_fits'] / 1000:.0f}k"
               if p.get("context_fits") else "-")
        status = p["status"]
        if status == "ok":
            status = f"ok ({p['age_days']:.0f}d)"
        warnings = list(p.get("warnings") or ())
        if warnings:
            # C1-F16: a compact flag in the row plus the detail lines below.
            status += " !"
            warning_rows.append((p["name"], warnings))
        name = ("* " if p["active"] else "  ") + p["name"]
        tags = ", ".join(p.get("specialties") or ()) or "-"
        rows.append((name, p["model"] or "-", p["tier"] or "-", tags, fit, ev,
                     tok, ctx, status))
    width = [len(h) for h in header]
    for r in rows:
        for i, cell in enumerate(r):
            width[i] = max(width[i], len(cell))
    sep = "  ".join("-" * w for w in width)
    lines = ["  ".join(h.ljust(width[i]) for i, h in enumerate(header)), sep]
    lines += ["  ".join(c.ljust(width[i]) for i, c in enumerate(r))
              for r in rows]
    if warning_rows:
        lines.append("")
        for pname, warnings in warning_rows:
            for warning in warnings:
                lines.append(f"  ! {pname}: {_compact_warning(warning)}")
    if recommend_rows:
        lines.append("")
        lines.append(i18n.t("profiles.recommend_title"))
        for role in ("default_profile", "escalate", "verifier", "planner",
                     "summarizer"):
            rec = recommend_rows.get(role)
            if rec and rec.get("name"):
                lines.append(f"  {role:<16} {rec['name']:<16} {rec['reason']}")
            elif rec:
                lines.append(f"  {role:<16} -                 {rec['reason']}")
    return "\n".join(lines)
