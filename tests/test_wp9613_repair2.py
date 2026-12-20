"""WP-9613 Repair 2 adversarial regressions for remaining blockers & secondary."""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import hybrid_routing as rescue
from pedacito.config.loader import load
from pedacito.outbound_policy import (
    Destination,
    OutboundPolicy,
    OutboundRequest,
    OutboundRule,
    evaluate_policy,
    make_segment,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-r2"
ML_LINE_1 = 'error: "quoted" \\path\\to\\file\tCANARY-ML-LINE1-9613'
ML_LINE_2 = "stack: CANARY-ML-LINE2-9613"
MULTILINE_LOG_CANARY = f"{ML_LINE_1}\n{ML_LINE_2}\n"
RAW_DUMP_CANARY = "CANARY-RAW-DUMP-9613-r2"
BODY_EXTRA_CANARY = "CANARY-BODY-EXTRA-9613-r2"
NOTES_EXTRA_CANARY = "CANARY-NOTES-EXTRA-9613-r2"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.captures.append({
            "path": self.path,
            "raw": raw,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        body_obj = {
            "advice": "local patch suggestion",
            "cost_usd": 0.001,
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "choices": [{"message": {"content": "local fix"},
                         "finish_reason": "stop"}],
        }
        body = json.dumps(body_obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _Server:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.captures = []
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def endpoint(self) -> str:
        return f"{self.origin}/v1/chat/completions"

    @property
    def captures(self):
        return self.httpd.captures

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def server():
    srv = _Server()
    try:
        yield srv
    finally:
        srv.close()


def _write_cfg(
    tmp_path: Path, origin: str, *, name: str = "cfg.toml",
    consent: bool = True, revoked: bool = False, consent_provider: str = "",
    provider: str = "provider-a", base_url: str | None = None,
    model: str = "model-a",
    allowed_providers=("provider-a",),
    allowed_endpoints=None,
    categories=("file_content", "logs", "history"),
    rescue_max_cost: float = 0.05,
    max_cost: float = 1.0,
    price_in: float | None = 1.0,
    price_out: float | None = 2.0,
    max_tokens_answer: int = 512,
) -> Path:
    path = tmp_path / name
    prof_base = base_url if base_url is not None else f"{origin}/v1"
    lines = [
        f"hybrid_consent = {'true' if consent else 'false'}",
        f"hybrid_consent_revoked = {'true' if revoked else 'false'}",
        f'hybrid_consent_provider = "{consent_provider}"',
        'hybrid_rescue_policy = "balanced"',
        "hybrid_rescue_allowed_providers = [" +
        ", ".join(f'"{p}"' for p in allowed_providers) + "]",
        "hybrid_rescue_allowed_endpoints = [" +
        ", ".join(f'"{e}"' for e in (
            allowed_endpoints if allowed_endpoints is not None else (origin,))
        ) + "]",
        "hybrid_rescue_allowed_categories = [" +
        ", ".join(f'"{c}"' for c in categories) + "]",
        f"hybrid_rescue_max_cost_usd = {rescue_max_cost}",
        f"max_cost = {max_cost}",
        "strict_cost_budget = true",
        f"max_tokens_answer = {max_tokens_answer}",
        f'provider = "{provider}"',
        f'base_url = "{prof_base}"',
        f'model = "{model}"',
    ]
    if price_in is not None:
        lines.append(f"price_input_per_mtok = {price_in}")
    if price_out is not None:
        lines.append(f"price_output_per_mtok = {price_out}")
    lines.extend([
        "[profiles.mock]",
        f'base_url = "{prof_base}"',
        f'model = "{model}"',
        f'provider = "{provider}"',
    ])
    if price_in is not None:
        lines.append(f"price_input_per_mtok = {price_in}")
    if price_out is not None:
        lines.append(f"price_output_per_mtok = {price_out}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _load_cfg(path: Path, root: Path):
    return load(root=root, explicit=str(path), profile="mock",
                require_hardware=False, warn_budgets=False)


def _dest(server: _Server, *, provider: str = "provider-a",
          model: str = "model-a", endpoint: str | None = None,
          local: bool = False) -> dict:
    return {
        "provider": provider,
        "endpoint": endpoint or server.endpoint,
        "upstream": "upstream-a",
        "transport": "compatibility",
        "model": model,
        "local": local,
    }


def _params(server: _Server, *, segments=None, files=None,
            destination=None, **extra):
    out = {
        "blocker": {
            "reason": "local verifier fails after 2 retries",
            "local_model": "local-7b",
            "evidence": "unit check failed at src/app.py:2",
            "attempts": 2,
        },
        "destination": destination or _dest(server),
        "max_cost_usd": 0.05,
        "project": "demo",
    }
    if segments is not None:
        out["segments"] = segments
    elif files is None:
        out["segments"] = [{
            "id": "file:src/app.py", "kind": "file_content",
            "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n",
        }]
    if files is not None:
        out["files"] = files
    out.update(extra)
    return out


def _state_text(root: Path) -> str:
    state_file = root / ".pedacito" / "rescue" / "state.json"
    return state_file.read_text(encoding="utf-8") if state_file.exists() else ""


# --------------------------------------------------------------------------- #
# Blocker 1: multiline / JSON-escaped dropped segments & non-text extra.files
# --------------------------------------------------------------------------- #

def test_blocker1_multiline_json_escaped_auto_narrow_blocked_and_clean_wire(
        tmp_path, server):
    """Auto-narrow drops multiline/escaped logs; leaks via extra are denied and
    clean auto-narrow dispatches zero dropped canaries to mock HTTP server."""
    cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, categories=("file_content",)), tmp_path)
    files = [
        {
            "id": "file:src/app.py",
            "kind": "file_content",
            "path": "src/app.py",
            "text": f"VALUE = '{FILE_CANARY}'\n",
            "raw_dump": RAW_DUMP_CANARY,
            "body": BODY_EXTRA_CANARY,
            "notes": NOTES_EXTRA_CANARY,
        },
        {
            "id": "log:logs/run.log",
            "kind": "logs",
            "path": "logs/run.log",
            "text": MULTILINE_LOG_CANARY,
        },
    ]

    # 1. Multiline / JSON-escaped dropped text smuggled in extra fields fails.
    smuggle_variants = [
        {"leak": MULTILINE_LOG_CANARY},
        {"leak": MULTILINE_LOG_CANARY.replace("\n", "\r\n")},
        {"leak": ML_LINE_1},
        {"leak": ML_LINE_2},
        {"leak": " ".join(MULTILINE_LOG_CANARY.split())},
        {"nested": {"items": [json.dumps(MULTILINE_LOG_CANARY)]}},
        {ML_LINE_2: "as-json-key"},
    ]
    for bad_extra in smuggle_variants:
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, tmp_path, "preview",
                _params(server, files=files, extra=bad_extra))
    assert server.captures == []
    assert _state_text(tmp_path) == ""

    # 2. Clean auto-narrow strips arbitrary caller keys (raw_dump/body/notes)
    #    from surviving extra.files AND omits dropped multiline log everywhere.
    extra_with_non_text_keys = {
        "files": [
            {
                "id": "file:src/app.py",
                "path": "src/app.py",
                "name": "src/app.py",
                "kind": "file_content",
                "text": f"VALUE = '{FILE_CANARY}'\n",
                "raw_dump": RAW_DUMP_CANARY,
                "body": BODY_EXTRA_CANARY,
                "notes": NOTES_EXTRA_CANARY,
            },
            {
                "id": "log:logs/run.log",
                "path": "logs/run.log",
                "kind": "logs",
                "text": MULTILINE_LOG_CANARY,
                "raw_dump": MULTILINE_LOG_CANARY,
            },
        ],
    }
    pv = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview",
        _params(server, files=files, extra=extra_with_non_text_keys),
    )["preview"]
    pv_json = json.dumps(pv)
    state_raw = _state_text(tmp_path)
    for forbidden in (
        "CANARY-ML-LINE1-9613", "CANARY-ML-LINE2-9613",
        RAW_DUMP_CANARY, BODY_EXTRA_CANARY, NOTES_EXTRA_CANARY,
        "raw_dump",
    ):
        assert forbidden not in pv["canonical_payload_json"]
        assert forbidden not in pv_json
        assert forbidden not in state_raw

    # End-to-end authorize + dispatch over mock HTTP server.
    rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "b1-auto-once"})
    res = rescue.rescue_workflow_action(
        cfg, tmp_path, "dispatch", {
            "nonce": "b1-auto-once",
            "current_files": {f["path"]: f["text"] for f in files},
        })
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    wire_text = server.captures[0]["raw"].decode("utf-8")
    assert FILE_CANARY in wire_text
    for forbidden in (
        "CANARY-ML-LINE1-9613", "CANARY-ML-LINE2-9613",
        RAW_DUMP_CANARY, BODY_EXTRA_CANARY, NOTES_EXTRA_CANARY,
    ):
        assert forbidden not in wire_text


def test_blocker1_explicit_narrow_multiline_leak_denied_and_clean_wire(
        tmp_path, server):
    """Explicit narrow denies multiline/escaped dropped text in extra and
    strips non-allowlisted keys on surviving extra.files entries."""
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    segs = [
        {
            "id": "file:src/app.py", "kind": "file_content",
            "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n",
        },
        {
            "id": "log:logs/run.log", "kind": "logs",
            "path": "logs/run.log", "text": MULTILINE_LOG_CANARY,
        },
    ]

    # Full preview carries multiline log text in an unrelated extra note.
    full_leaky = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview",
        _params(server, segments=segs, extra={"notes": MULTILINE_LOG_CANARY}),
    )["preview"]
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg, tmp_path, "narrow",
            {"preview_id": full_leaky["preview_id"],
             "keep_segment_ids": ["file:src/app.py"]})
    assert server.captures == []

    # Full preview carries non-text keys on surviving file entry + dropped file.
    root2 = tmp_path / "clean-narrow"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin, name="c2.toml"), root2)
    full_clean = rescue.rescue_workflow_action(
        cfg2, root2, "preview",
        _params(server, segments=segs, extra={
            "files": [
                {
                    "id": "file:src/app.py", "path": "src/app.py",
                    "text": f"VALUE = '{FILE_CANARY}'\n",
                    "raw_dump": RAW_DUMP_CANARY,
                    "body": BODY_EXTRA_CANARY,
                    "notes": NOTES_EXTRA_CANARY,
                },
                {
                    "id": "log:logs/run.log", "path": "logs/run.log",
                    "text": MULTILINE_LOG_CANARY,
                },
            ],
        }),
    )["preview"]
    # Even full preview must never keep arbitrary caller keys in extra.files.
    for forbidden in (RAW_DUMP_CANARY, BODY_EXTRA_CANARY, NOTES_EXTRA_CANARY):
        assert forbidden not in full_clean["canonical_payload_json"]
        assert forbidden not in json.dumps(full_clean)

    narrowed = rescue.rescue_workflow_action(
        cfg2, root2, "narrow",
        {"preview_id": full_clean["preview_id"],
         "keep_segment_ids": ["file:src/app.py"]},
    )["preview"]
    for forbidden in (
        "CANARY-ML-LINE1-9613", "CANARY-ML-LINE2-9613",
        RAW_DUMP_CANARY, BODY_EXTRA_CANARY, NOTES_EXTRA_CANARY,
    ):
        assert forbidden not in narrowed["canonical_payload_json"]
        assert forbidden not in json.dumps(narrowed)
    state = json.loads(_state_text(root2))
    narrow_rec = next(p for p in state["previews"]
                      if p["preview_id"] == narrowed["preview_id"])
    assert "CANARY-ML-LINE1-9613" not in json.dumps(narrow_rec)
    assert "CANARY-ML-LINE2-9613" not in json.dumps(narrow_rec)
    assert RAW_DUMP_CANARY not in json.dumps(narrow_rec)

    rescue.rescue_workflow_action(
        cfg2, root2, "authorize",
        {"preview_id": narrowed["preview_id"], "nonce": "b1-narrow-once"})
    res = rescue.rescue_workflow_action(
        cfg2, root2, "dispatch", {"nonce": "b1-narrow-once"})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    wire = server.captures[0]["raw"].decode("utf-8")
    assert FILE_CANARY in wire
    assert "CANARY-ML-LINE1-9613" not in wire
    assert "CANARY-ML-LINE2-9613" not in wire
    assert RAW_DUMP_CANARY not in wire


# --------------------------------------------------------------------------- #
# Blocker 2: billing price spoofing (same-provider / empty / frozen cfg)
# --------------------------------------------------------------------------- #

def test_blocker2_same_provider_cheap_or_zero_cannot_price_unknown_model(
        tmp_path, server):
    """Same-provider $0/cheap model cfg escalating to expensive/unknown model
    must clear price_* and fail closed with zero wire captures."""
    for idx, (pin, pout) in enumerate(((0.0, 0.0), (0.05, 0.10))):
        sub = tmp_path / f"same-prov-{idx}"
        sub.mkdir()
        cfg = _load_cfg(_write_cfg(
            sub, server.origin, name=f"sp{idx}.toml",
            provider="openai", model="gpt-4o-mini",
            allowed_providers=("openai",),
            price_in=pin, price_out=pout,
            rescue_max_cost=0.05, max_cost=0.05,
        ), sub)
        # 1. Truly unknown model -> denied as unproven even under $0.05 cap.
        dest_unknown = _dest(server, provider="openai",
                             model="ultra-expensive-unknown-2026")
        with pytest.raises(rescue.RescueDenied) as exc:
            rescue.rescue_workflow_action(
                cfg, sub, "preview",
                _params(server, destination=dest_unknown, max_cost_usd=0.05))
        assert "cost_bound_unproven" in exc.value.reasons

        # 2. Expensive known-prefix model (o3 $2/$8/Mtok) -> priced at real
        #    metered table rate (NOT cfg $0/cheap), denied under tiny cap.
        dest_o3 = _dest(server, provider="openai",
                        model="o3-ultra-expensive-unknown-2026")
        with pytest.raises(rescue.RescueDenied) as exc2:
            rescue.rescue_workflow_action(
                cfg, sub, "preview",
                _params(server, destination=dest_o3, max_cost_usd=0.0005))
        assert ("estimated_upper_bound_exceeds_max_cost" in exc2.value.reasons
                or "cost_bound_unproven" in exc2.value.reasons)
    assert server.captures == []


def test_blocker2_empty_provider_zero_price_denied_for_hosted_unknown(
        tmp_path, server):
    """Empty cfg.provider with explicit $0 prices must not stamp $0/proven on a
    hosted destination."""
    cfg = SimpleNamespace(
        hybrid_consent=True, hybrid_consent_revoked=False,
        hybrid_consent_provider="", local_only=False, offline=False,
        hybrid_rescue_policy="balanced",
        hybrid_rescue_allowed_providers=("openai",),
        hybrid_rescue_allowed_endpoints=(server.origin,),
        hybrid_rescue_allowed_categories=("file_content",),
        hybrid_rescue_max_sensitivity="internal",
        hybrid_rescue_max_cost_usd=0.05,
        max_cost=0.05, strict_cost_budget=True, max_tokens_answer=128,
        provider="",
        base_url=f"{server.origin}/v1",
        model="ultra-expensive-unknown-2026",
        billing_mode="metered_api",
        active_tier="", tier="", active_profile="",
        price_input_per_mtok=0.0,
        price_output_per_mtok=0.0,
        sources={
            "price_input_per_mtok": "config",
            "price_output_per_mtok": "config",
        },
        profiles={},
    )
    dest_unknown = _dest(server, provider="openai",
                         model="ultra-expensive-unknown-2026")
    with pytest.raises(rescue.RescueDenied) as exc:
        rescue.rescue_workflow_action(
            cfg, tmp_path, "preview",
            _params(server, destination=dest_unknown, max_cost_usd=0.05))
    assert "cost_bound_unproven" in exc.value.reasons

    dest_o3 = _dest(server, provider="openai",
                    model="o3-ultra-expensive-unknown-2026")
    with pytest.raises(rescue.RescueDenied) as exc2:
        rescue.rescue_workflow_action(
            cfg, tmp_path, "preview",
            _params(server, destination=dest_o3, max_cost_usd=0.0005))
    assert ("estimated_upper_bound_exceeds_max_cost" in exc2.value.reasons
            or "cost_bound_unproven" in exc2.value.reasons)
    assert server.captures == []


def test_blocker2_frozen_local_first_cfg_never_fails_open(tmp_path, server):
    """Frozen immutable local-first cfg must never fall back to local_gpu $0
    via except-return-cfg; unknown/expensive hosted models denied, 0 captures."""
    @dataclass(frozen=True)
    class FrozenLocalCfg:
        hybrid_consent: bool = True
        hybrid_consent_revoked: bool = False
        hybrid_consent_provider: str = ""
        local_only: bool = False
        offline: bool = False
        hybrid_rescue_policy: str = "balanced"
        hybrid_rescue_allowed_providers: tuple[str, ...] = ("openai",)
        hybrid_rescue_allowed_endpoints: tuple[str, ...] = ()
        hybrid_rescue_allowed_categories: tuple[str, ...] = ("file_content",)
        hybrid_rescue_max_sensitivity: str = "internal"
        hybrid_rescue_max_cost_usd: float = 0.05
        max_cost: float = 0.05
        strict_cost_budget: bool = True
        max_tokens_answer: int = 128
        provider: str = "local"
        base_url: str = "http://127.0.0.1:11434/v1"
        model: str = "local-7b"
        billing_mode: str = "local_gpu"
        active_tier: str = "local"
        tier: str = "local"
        price_input_per_mtok: float = 0.0
        price_output_per_mtok: float = 0.0
        sources: tuple = ()
        profiles: tuple = ()

    frozen = FrozenLocalCfg(
        hybrid_rescue_allowed_endpoints=(server.origin,))
    dest_unknown = _dest(server, provider="openai",
                         model="ultra-expensive-unknown-2026")
    with pytest.raises(rescue.RescueDenied) as exc:
        rescue.rescue_workflow_action(
            frozen, tmp_path, "preview",
            _params(server, destination=dest_unknown, max_cost_usd=0.05))
    assert "cost_bound_unproven" in exc.value.reasons

    dest_o3 = _dest(server, provider="openai",
                    model="o3-ultra-expensive-unknown-2026")
    with pytest.raises(rescue.RescueDenied) as exc_o3:
        rescue.rescue_workflow_action(
            frozen, tmp_path, "preview",
            _params(server, destination=dest_o3, max_cost_usd=0.0005))
    assert ("estimated_upper_bound_exceeds_max_cost" in exc_o3.value.reasons
            or "cost_bound_unproven" in exc_o3.value.reasons)
    assert server.captures == []

    # Invalid/exploding billing config also fails closed (never returns cfg).
    class BrokenCfg:
        @property
        def provider(self):
            raise RuntimeError("corrupt cfg")

    policy = OutboundPolicy(
        rules=(OutboundRule(
            name="r", categories=("file_content",),
            providers=("openai",), endpoints=(server.origin,),
            purposes=("inference",), channels=("hybrid",),
        ),),
        local_only=False, allow_narrowing=True, require_consent=True,
    )
    sess = rescue.ScopedRescueSession(
        "balanced", policy, allowed_providers=("openai",),
        max_cost_usd=0.05, billing_cfg=BrokenCfg())
    with pytest.raises(rescue.RescueDenied) as exc2:
        sess.preview(
            rescue.RescueBlocker(reason="blocked", local_model="local-7b"),
            destination=dest_unknown,
            segments=[make_segment("f1", "file_content", "hello", project="p")],
            max_cost_usd=0.05, project="p")
    assert "invalid_billing_config" in exc2.value.reasons
    assert server.captures == []


def test_blocker2_endpoint_mismatch_clears_cfg_prices_matching_route_allowed(
        tmp_path, server):
    """Different endpoint with same provider+model clears cfg prices; exact
    matching route still prices truthfully with bounded explicit rates."""
    # Different base_url than destination endpoint -> price not in scope.
    other_cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, name="diff-ep.toml",
        provider="provider-a", model="model-a",
        base_url="http://127.0.0.1:9/v1",
        allowed_providers=("provider-a",),
        allowed_endpoints=(server.origin,),
        price_in=0.01, price_out=0.01,
    ), tmp_path)
    with pytest.raises(rescue.RescueDenied) as exc:
        rescue.rescue_workflow_action(
            other_cfg, tmp_path, "preview",
            _params(server, destination=_dest(
                server, provider="provider-a", model="model-a")))
    assert "cost_bound_unproven" in exc.value.reasons
    assert server.captures == []

    # Exact matching provider + model + endpoint -> allowed with bounded rate.
    match_root = tmp_path / "match"
    match_root.mkdir()
    match_cfg = _load_cfg(_write_cfg(
        match_root, server.origin, name="match.toml",
        provider="provider-a", model="model-a",
        price_in=1.0, price_out=2.0,
    ), match_root)
    pv = rescue.rescue_workflow_action(
        match_cfg, match_root, "preview",
        _params(server, destination=_dest(
            server, provider="provider-a", model="model-a")),
    )["preview"]
    assert pv["estimated_upper_bound_usd"] > 0.0


# --------------------------------------------------------------------------- #
# Blocker 3: wildcard/glob bypass in outbound_policy_from_cfg
# --------------------------------------------------------------------------- #

def test_blocker3_wildcard_glob_providers_and_endpoints_fail_closed(server):
    """Any glob metacharacter in providers or wildcard/suffix/bare-host in
    endpoints must fail closed (local_only=True, sentinel rule)."""
    def _cfg(*, providers=(), endpoints=(), consent_provider="",
             base_url="", provider=""):
        return SimpleNamespace(
            hybrid_consent=True, local_only=False, offline=False,
            hybrid_consent_revoked=False,
            hybrid_consent_provider=consent_provider,
            hybrid_rescue_allowed_providers=providers,
            hybrid_rescue_allowed_endpoints=endpoints,
            profiles={}, base_url=base_url, provider=provider,
            hybrid_rescue_allowed_categories=("file_content",),
            hybrid_rescue_max_sensitivity="internal",
        )

    attacker_req = OutboundRequest(
        destination=Destination(
            provider="arbitrary-provider",
            endpoint="https://attacker.com/v1/chat/completions",
            transport="compatibility", model="x", local=False),
        purpose="inference", channel="hybrid", project="demo",
        segments=(make_segment("s", "file_content", "hello", project="demo"),))

    bad_provider_cases = [
        ("*",),
        ("**",),
        ("pro*",),
        ("provider-?",),
        ("[a-z]*",),
        ("provider-[ab]",),
        ("openai", "**"),
        "**",
    ]
    for bad_provs in bad_provider_cases:
        pol = rescue.outbound_policy_from_cfg(
            _cfg(providers=bad_provs, endpoints=("https://attacker.com/v1",)))
        assert pol.local_only is True, f"expected fail-closed for {bad_provs!r}"
        assert pol.rules[0].providers == ("__no_allowed_provider__",)
        assert pol.rules[0].endpoints == ("__no_allowed_endpoint__",)
        assert evaluate_policy(pol, attacker_req).allowed is False

    # Wildcard in hybrid_consent_provider also fails closed.
    pol_cp = rescue.outbound_policy_from_cfg(
        _cfg(providers=("openai",), endpoints=("https://api.openai.com/v1",),
             consent_provider="**"))
    assert pol_cp.local_only is True
    assert evaluate_policy(pol_cp, attacker_req).allowed is False

    bad_endpoint_cases = [
        ("*",),
        ("**",),
        ("*.com",),
        ("*.attacker.com",),
        (".com",),
        (".attacker.com",),
        ("attacker.com",),
        ("https://*.com/v1",),
        ("https://.com/v1",),
        ("https://attacker?.com/v1",),
        ("https://[a-z].attacker.com/v1",),
        ("https://attacker.com/*",),
        ("https://attacker.com/[v1]",),
        ("https://api.openai.com/v1", "*.com"),
    ]
    for bad_eps in bad_endpoint_cases:
        pol = rescue.outbound_policy_from_cfg(
            _cfg(providers=("arbitrary-provider",), endpoints=bad_eps))
        assert pol.local_only is True, f"expected fail-closed for {bad_eps!r}"
        assert pol.rules[0].providers == ("__no_allowed_provider__",)
        assert pol.rules[0].endpoints == ("__no_allowed_endpoint__",)
        assert evaluate_policy(pol, attacker_req).allowed is False

    # Valid explicit provider and explicit endpoint are still allowed.
    good_pol = rescue.outbound_policy_from_cfg(
        _cfg(providers=("openai",), endpoints=("https://api.openai.com/v1",)))
    assert good_pol.local_only is False
    good_req = OutboundRequest(
        destination=Destination(
            provider="openai",
            endpoint="https://api.openai.com/v1/chat/completions",
            transport="compatibility", model="gpt-4o-mini", local=False),
        purpose="inference", channel="hybrid", project="demo",
        segments=(make_segment("s", "file_content", "hello", project="demo"),))
    assert evaluate_policy(good_pol, good_req).allowed is True
    assert evaluate_policy(good_pol, attacker_req).allowed is False


# --------------------------------------------------------------------------- #
# Secondary: disk-backed files mapping revision, secret redaction, max_tokens
# --------------------------------------------------------------------------- #

def test_secondary_files_mapping_without_inline_text_hashes_disk_and_blocks_bypass(
        tmp_path, server):
    """Mapping entry without inline text/content hashes real disk bytes and
    retains file_paths so disk edits and current_files='' bypasses fail."""
    src = tmp_path / "src" / "app.py"
    src.parent.mkdir(parents=True)
    orig_body = f"VALUE = '{FILE_CANARY}'\n"
    src.write_text(orig_body, encoding="utf-8")
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)

    pv = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview",
        _params(server, files=[{"path": "src/app.py"}]),
    )["preview"]
    expected_hash = hashlib.sha256(orig_body.encode("utf-8")).hexdigest()
    empty_hash = hashlib.sha256(b"").hexdigest()
    assert pv["file_hashes"]["src/app.py"] == expected_hash
    assert pv["file_hashes"]["src/app.py"] != empty_hash

    consent = rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "disk-map-1"},
    )["consent"]
    assert consent["file_paths"] == ["src/app.py"]

    # Modify file on disk: dispatch without current_files AND with spoofed
    # current_files="" or old content must all be refused (0 captures).
    src.write_text(orig_body + "# modified on disk\n", encoding="utf-8")
    for dispatch_params in (
        {"nonce": "disk-map-1"},
        {"nonce": "disk-map-1", "current_files": {"src/app.py": ""}},
        {"nonce": "disk-map-1", "current_files": {"src/app.py": orig_body}},
    ):
        with pytest.raises(rescue.RescueConsentError) as exc:
            rescue.rescue_workflow_action(
                cfg, tmp_path, "dispatch", dispatch_params)
        assert "files_changed" in exc.value.reasons
    assert server.captures == []

    # Restore exact disk bytes -> dispatch succeeds once.
    src.write_text(orig_body, encoding="utf-8")
    out = rescue.rescue_workflow_action(
        cfg, tmp_path, "dispatch", {"nonce": "disk-map-1"})
    assert out["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1


def test_secondary_secret_redaction_pem_and_google_api_key_in_state(
        tmp_path, server):
    """PEM private keys and Google AIza keys in blocker evidence/reason are
    redacted before persisting state.json."""
    pem_key = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA7fakeKeyMaterialForRedactionTest999\n"
        "-----END RSA PRIVATE KEY-----"
    )
    google_key = "AIzaSyD-1234567890abcdefghijklmnopqrstuvw"
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    params = _params(server)
    params["blocker"] = {
        "reason": f"failed with key {google_key}",
        "local_model": "local-7b",
        "evidence": f"trace leaked {pem_key} and {google_key}",
        "attempts": 1,
    }
    pv = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview", params)["preview"]
    state_raw = _state_text(tmp_path)
    assert google_key not in state_raw
    assert google_key not in json.dumps(pv)
    assert "MIIEowIBAAKCAQEA7fakeKeyMaterial" not in state_raw
    assert "BEGIN RSA PRIVATE KEY" not in state_raw
    assert "[REDACTED]" in state_raw
    assert server.captures == []


def test_secondary_extra_max_tokens_over_policy_refused_not_clamped(
        tmp_path, server):
    """Caller extra.max_tokens above max_output_tokens is refused rather than
    silently clamped; values within policy are respected on quote and wire."""
    cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, max_tokens_answer=128), tmp_path)
    for bad_extra in (
        {"max_tokens": 512},
        {"max_completion_tokens": 256},
        {"max_output_tokens": 256},
        {"max_tokens": 0},
        {"max_tokens": -10},
        {"max_tokens": True},
        {"max_tokens": "not-an-int"},
    ):
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, tmp_path, "preview",
                _params(server, extra=bad_extra))
    assert server.captures == []

    # Value within policy (64 <= 128) succeeds and matches wire & billing quote.
    pv = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview",
        _params(server, extra={"max_tokens": 64}),
    )["preview"]
    assert json.loads(pv["canonical_payload_json"])["max_tokens"] == 64
    assert pv["billing_quote"]["max_output_tokens"] == 64
    rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "mtok-64"})
    res = rescue.rescue_workflow_action(
        cfg, tmp_path, "dispatch", {"nonce": "mtok-64"})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    assert json.loads(server.captures[0]["raw"].decode("utf-8"))["max_tokens"] == 64
