"""WP-9317 P1 (slice 17B): discovery, doctor & calibration services.

Hermetic: fake loopback servers, isolated card storage and scripted clients
only -- no hosted traffic, no real model server, no writes outside tmp_path.

Covers the slice's verification list: broken template, parser failure, low
VRAM, offline recovery, stale cards, and the sanitized export/import
round trip.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import calibration, config_editor, discovery, doctor, \
    evalrun, inference_opt, modelcard, profiles
from pedacito.config import Config
from pedacito.local_server import LocalHTTPServer

FROZEN = 1_700_000_000.0


# ------------------------------------------------------------ fake servers

def _serve(routes):
    """Start a fake server on a loopback port; returns (server, url)."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            hit = routes.get(path)
            if hit is None:
                self.send_response(404)
                self.end_headers()
                return
            code, payload = hit
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def server(monkeypatch):
    """`start(routes) -> (srv, url)`; every server shuts down at teardown."""
    monkeypatch.delenv("PEDACITO_DISCOVERY_URLS", raising=False)
    started = []

    def start(routes):
        srv, url = _serve(routes)
        started.append(srv)
        return srv, url

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def _lmstudio():
    return {
        "/api/v0/models": (200, {"data": [{"id": "lm/model-a"}]}),
        "/v1/models": (200, {"data": [{"id": "lm/model-a"}]}),
    }


def _ollama():
    return {
        "/api/version": (200, {"version": "0.5.0"}),
        "/api/tags": (200, {"models": [{"name": "qwen3:14b"}]}),
        "/v1/models": (200, {"data": [{"id": "qwen3:14b"}]}),
    }


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(evalrun, "eval_reports", lambda: {})
    return tmp_path / "home"


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = kw.pop("base_url", "http://localhost:11434/v1")
    cfg.model = kw.pop("model", "qwen3:14b")
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# ------------------------------------------------------------ discovery scan

def test_scan_servers_records_evidence_per_candidate(server):
    srv, url = server(_lmstudio())
    try:
        scan = discovery.scan_servers(urls=[url], ports=())
        assert scan["version"] == discovery.SCAN_VERSION
        # the explainable scan agrees with the plain one
        assert scan["servers"] == discovery.discover_servers(urls=[url],
                                                             ports=())
        assert scan["unreachable"] == [] and scan["no_answer"] == []
        cand = scan["candidates"][0]
        assert cand["status"] == "found"
        assert cand["label"] == "LM Studio"
        assert cand["base_url"] == url + "/v1"
        assert cand["models"] == ["lm/model-a"]
        # the evidence explains the label: the endpoints that answered
        assert cand["evidence"]["/api/v0/models"] is True
        assert cand["evidence"]["/v1/models"] is True
        assert cand["evidence"]["/api/v1/health"] is False
        assert json.dumps(scan)  # plain JSON-serializable data
    finally:
        srv.shutdown()
        srv.server_close()


def test_scan_servers_offline_recovery(server):
    """A server found while running must be reported unreachable once it is
    down, with the recovery record the doctor turns into guidance."""
    srv, url = server(_ollama())
    scan = discovery.scan_servers(urls=[url], ports=())
    assert scan["servers"], "the running server must be found"
    assert scan["candidates"][0]["status"] == "found"
    srv.shutdown()
    srv.server_close()
    scan2 = discovery.scan_servers(urls=[url], ports=())
    assert scan2["servers"] == []
    assert discovery.normalize_url(url) in scan2["unreachable"]
    cand = scan2["candidates"][0]
    assert cand["status"] == "unreachable"
    assert cand["evidence"] == {}


def test_scan_servers_lists_no_answer_candidates(server):
    """Listening but answering no known endpoint is `no-answer`, not
    `unreachable`: the doctor distinguishes the two recovery steps."""
    srv, url = server({})          # every path 404s
    try:
        scan = discovery.scan_servers(urls=[url], ports=())
        assert scan["servers"] == []
        assert scan["unreachable"] == []
        assert discovery.normalize_url(url) in scan["no_answer"]
        assert scan["candidates"][0]["status"] == "no-answer"
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------ doctor: cards

def _card(model="qwen3:14b", url="http://localhost:11434/v1", ts=None,
          version=None, notes=()):
    return {"version": version or modelcard.CARD_VERSION,
            "key": f"{url.rstrip('/')}|{model}", "ts": ts or time.time(),
            "model": model, "url": url,
            "measured": {"overall": 0.8, "tok_per_s": 30.0,
                         "size_bytes": 9_000_000_000, "context_length": 32768},
            "choices": {"temperature": 0.3}, "notes": list(notes),
            "repeats": 3, "seconds": 1.0}


def test_doctor_flags_stale_and_drifted_cards():
    now = FROZEN
    cards = {
        "old": _card(ts=now - 40 * 86400),
        "drift": _card(ts=now - 86400, version=modelcard.CARD_VERSION - 1),
        "fresh": _card(ts=now - 86400),
        "junk": "not a card",
    }
    findings = doctor.check_model_cards(cards, now=now)
    by_id = {f["id"]: f for f in findings}
    assert "card:fresh" not in by_id
    assert "card:old" in by_id and "card:drift" in by_id
    assert "card:junk" in by_id
    # stale: explainable age evidence against the TTL
    old = by_id["card:old"]
    assert old["severity"] == "warning"
    assert old["evidence"]["age_days"] > modelcard.CARD_TTL_DAYS
    assert old["evidence"]["ttl_days"] == modelcard.CARD_TTL_DAYS
    assert "TTL" in old["message"]
    # drifted: the version evidence
    drift = by_id["card:drift"]
    assert drift["evidence"]["version"] == modelcard.CARD_VERSION - 1
    assert drift["evidence"]["expected_version"] == modelcard.CARD_VERSION
    # corrupt: an error, not a warning
    assert by_id["card:junk"]["severity"] == "error"
    # every finding explains itself
    for finding in findings:
        assert finding["message"].strip()
        assert finding["action"].strip()
        assert finding["evidence"]


def test_stale_card_row_and_doctor_agree(home):
    """A card past the TTL reads `stale` in the profile listing AND the
    doctor explains why."""
    cfg = _cfg(profiles={"qwen": {"model": "qwen3:14b",
                                  "base_url": "http://localhost:11434/v1"}})
    card = _card(ts=FROZEN - 40 * 86400)
    modelcard.save_card(card)
    rows = profiles.list_profiles(cfg)
    assert rows[0]["status"] == "stale"
    findings = doctor.check_model_cards({card["key"]: card}, now=FROZEN)
    assert [f["id"] for f in findings] == [f"card:{card['key']}"]


# ------------------------------------------------------------ doctor: templates

def test_doctor_flags_broken_chat_templates():
    bodies = {
        "broken": {"model": "m", "chat_template": "You are {{ helpful"},
        "broken_tag": {"model": "m2", "template": "{% for m in messages"},
        "not_text": {"model": "m3", "chat_template": {"role": "system"}},
        "valid": {"model": "m4", "chat_template": "{{ messages }}"},
        "unset": {"model": "m5"},
    }
    findings = doctor.check_chat_templates(bodies)
    by_id = {f["id"]: f for f in findings}
    assert "template:broken:chat_template" in by_id
    assert "template:broken_tag:template" in by_id
    assert "template:not_text:chat_template" in by_id
    assert "template:valid:chat_template" not in by_id
    assert "template:unset:chat_template" not in by_id
    broken = by_id["template:broken:chat_template"]
    assert broken["severity"] == "error"
    assert broken["evidence"]["open_braces"] == 1
    assert broken["evidence"]["close_braces"] == 0
    assert by_id["template:broken_tag:template"]["evidence"]["open_tags"] == 1
    assert by_id["template:broken_tag:template"]["evidence"][
        "close_tags"] == 0
    assert by_id["template:not_text:chat_template"]["evidence"][
        "type"] == "dict"


# ------------------------------------------------------------ doctor: parsers

def _row_with_parser(name, status):
    return {"name": name, "model": name,
            "compat": {"fingerprint": {"fields": {
                "reasoning_parser": {"value": {}, "status": status,
                                     "provenance": ""}}}}}


def test_doctor_flags_reasoning_parser_failure():
    bodies = {
        "thinker": {"model": "qwen3:14b", "thinking_level": "high"},
        "effort": {"model": "m2", "reasoning_effort": "high"},
        "plain": {"model": "m3"},
        "disabled": {"model": "m4", "thinking_level": "high",
                     "disable_thinking": True},
    }
    rows = [_row_with_parser("thinker", inference_opt.UNAVAILABLE),
            _row_with_parser("effort", inference_opt.MEASURED),
            _row_with_parser("plain", inference_opt.MEASURED),
            _row_with_parser("disabled", inference_opt.UNAVAILABLE)]
    findings = doctor.check_reasoning_parsers(bodies, rows=rows)
    ids = {f["id"] for f in findings}
    # thinking enabled with no parse surface: a finding
    assert "parser:thinker" in ids
    assert "parser:effort" not in ids        # the surface is measured
    assert "parser:plain" not in ids         # thinking not enabled
    assert "parser:disabled" not in ids      # explicitly disabled
    finding = next(f for f in findings if f["id"] == "parser:thinker")
    assert finding["severity"] == "warning"
    assert "thinking_level=high" in finding["evidence"]["thinking"]
    assert finding["evidence"]["parser_status"] == inference_opt.UNAVAILABLE


def test_doctor_flags_card_recorded_parser_failure():
    """A calibration that recorded a parser failure on the card surfaces as
    a doctor finding, attributed to the profile using that model."""
    card = _card(notes=["WARNING: reasoning parser failed on the empty "
                        "thinking block"])
    bodies = {"thinker": {"model": "qwen3:14b"}}
    findings = doctor.check_reasoning_parsers(bodies, rows=[],
                                              cards={card["key"]: card})
    assert [f["id"] for f in findings] == ["parser:thinker:card"]
    assert "parser failed" in findings[0]["message"]


# ------------------------------------------------------------ doctor: VRAM

def test_doctor_flags_low_vram():
    bodies = {
        "too_big": {"model": "m", "model_size_bytes": 12 * 1024 ** 3,
                    "vram_gb": 8},
        "fits": {"model": "m2", "model_size_bytes": 4 * 1024 ** 3,
                 "vram_gb": 8},
        "unknown": {"model": "m3"},                      # no size: can't tell
        "no_vram": {"model": "m4", "model_size_bytes": 12 * 1024 ** 3},
    }
    findings = doctor.check_vram_fit(bodies)
    assert [f["id"] for f in findings] == ["vram:too_big"]
    finding = findings[0]
    assert finding["severity"] == "warning"
    assert finding["evidence"]["size_bytes"] == 12 * 1024 ** 3
    assert finding["evidence"]["vram_gb"] == 8
    # the row's calibrated size feeds the check when the body has none
    rows = [{"name": "from_row", "size_bytes": 10 * 1024 ** 3}]
    bodies2 = {"from_row": {"model": "m5", "vram_gb": 8}}
    assert [f["id"] for f in doctor.check_vram_fit(bodies2, rows=rows)] == \
        ["vram:from_row"]


# ------------------------------------------------------------ doctor: reachability

def test_doctor_offline_recovery_guidance():
    scan = {"version": discovery.SCAN_VERSION, "servers": [],
            "candidates": [],
            "unreachable": ["http://127.0.0.1:9999"],
            "no_answer": ["http://127.0.0.1:8000"]}
    findings = doctor.check_server_reachability(scan)
    by_status = {f["evidence"]["status"]: f for f in findings}
    assert set(by_status) == {"unreachable", "no-answer"}
    assert "start the server" in by_status["unreachable"]["action"]
    assert "re-run the scan" in by_status["unreachable"]["action"]
    assert "logs" in by_status["no-answer"]["action"]
    # an absent scan is a skip, not a failure
    assert doctor.check_server_reachability(None) == []


def test_doctor_uses_scan_in_the_report():
    """A real offline scan flows into run_checks: the reachability findings
    appear and the check is no longer skipped."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"          # nothing listens on it
    scan = discovery.scan_servers(urls=[url], ports=())
    assert scan["unreachable"]
    report = doctor.run_checks(bodies={}, cards={}, scan=scan, now=FROZEN)
    checks = [f["check"] for f in report["findings"]]
    assert "server_reachability" in checks
    assert report["skipped"] == []
    # with a healthy scan the same report is healthy
    healthy = doctor.run_checks(bodies={}, cards={},
                                scan={"version": discovery.SCAN_VERSION,
                                      "servers": [("Ollama", url + "/v1",
                                                   ["qwen3:14b"])],
                                      "candidates": [], "unreachable": [],
                                      "no_answer": []},
                                now=FROZEN)
    assert healthy["summary"]["healthy"] is True
    assert healthy["findings"] == []


# ------------------------------------------------------------ doctor: safety

def test_doctor_profile_safety_reaudit():
    bodies = {
        "evil": {"model": "m", "api_key": "sk-x", "load_cmd": "sh -c evil",
                 "allow_shell": True, "workspace_root": "/home/dave/proj"},
        "pathy": {"model": "/home/dave/models/qwen.gguf"},
        "clean": {"model": "m2", "tier": "medium"},
    }
    findings = doctor.check_profile_safety(bodies)
    by_id = {f["id"]: f for f in findings}
    assert "safety:evil" in by_id and "safety:pathy" in by_id
    assert "safety:clean" not in by_id
    assert by_id["safety:evil"]["severity"] == "error"
    notes = " ".join(by_id["safety:evil"]["evidence"]["notes"])
    assert "api_key" in notes and "load_cmd" in notes


def test_doctor_report_is_reproducible():
    bodies = {"broken": {"model": "m", "chat_template": "{{ oops",
                         "thinking_level": "high",
                         "model_size_bytes": 12 * 1024 ** 3, "vram_gb": 8}}
    cards = {"old": _card(ts=FROZEN - 40 * 86400)}
    report = doctor.run_checks(bodies=bodies, cards=cards, now=FROZEN)
    again = doctor.run_checks(bodies=bodies, cards=cards, now=FROZEN)
    assert doctor.report_json(report) == doctor.report_json(again)
    # findings are sorted deterministically
    assert report["findings"] == sorted(
        report["findings"],
        key=lambda f: (f["check"], f["id"], f["subject"]))
    # the checks that ran and the ones skipped are both declared
    assert report["checks"] == list(doctor.CHECK_IDS)
    assert report["skipped"] == [{"check": "server_reachability",
                                  "reason": report["skipped"][0]["reason"]}]
    assert report["summary"]["findings"] == len(report["findings"])
    assert report["summary"]["healthy"] is False


# ------------------------------------------------------------ calibration: explain

def _row(name, fit, tok, ctx, tier="medium", repeats=3):
    return {"name": name, "model": name, "server": "http://x/v1",
            "tier": tier, "active": False, "fit": fit, "spread": 0.0,
            "tok_per_s": tok, "repeats": repeats, "context_fits": ctx,
            "status": "ok"}


def test_explain_recommendations_carry_rule_evidence():
    rows = [_row("worker", 0.80, 30.0, 32768),
            _row("slow", 0.70, 5.0, 32768),
            _row("tiny_ctx", 0.75, 40.0, 4096),
            _row("hosted_x", 0.90, 60.0, 131072, tier="hosted"),
            _row("unscored", None, None, None)]
    expl = calibration.explain_recommendations(rows)
    assert set(expl) == set(calibration.ROLES)
    worker = expl["default_profile"]
    assert worker["name"] == "worker"
    # the rules and thresholds that fired, as data
    rules = worker["evidence"]["rules"]
    assert any(r["rule"] == "generation speed floor"
               and r["threshold"] == profiles._WORKER_MIN_TOK_S
               for r in rules)
    assert any(r["rule"] == "context that fits"
               and r["threshold"] == profiles._WORKER_MIN_CONTEXT
               for r in rules)
    # every candidate with its evidence and why it lost
    cands = {c["name"]: c for c in worker["evidence"]["candidates"]}
    assert cands["worker"]["chosen"] is True
    assert cands["worker"]["rejected_because"] is None
    assert cands["hosted_x"]["rejected_because"].startswith("hosted profile")
    assert "context tokens" in cands["tiny_ctx"]["rejected_because"]
    assert "tok/s" in cands["slow"]["rejected_because"]
    assert cands["unscored"]["rejected_because"] == "no calibrated score"
    # the specialist role: the worker never competes, the gain floor shows
    spec = expl["verifier"]
    assert spec["name"] == "hosted_x"
    spec_c = {c["name"]: c for c in spec["evidence"]["candidates"]}
    assert spec_c["worker"]["rejected_because"] == "is the worker profile"
    assert spec_c["slow"]["rejected_because"].startswith("score")
    assert any(r["rule"] == "beats the worker's score by"
               and r["threshold"] == profiles._ESCALATE_MIN_GAIN
               for r in spec["evidence"]["rules"])
    # the summarizer: fastest eligible profile
    assert expl["summarizer"]["name"] == "hosted_x"
    summ_c = {c["name"]: c for c in expl["summarizer"]["evidence"]["candidates"]}
    assert summ_c["worker"]["rejected_because"].startswith("slower")
    # JSON-serializable data
    assert json.dumps(expl)


def test_explain_recommendations_carry_compat_digest():
    rows = [_row("w", 0.8, 30.0, 32768)]
    rows[0]["compat"] = {"digest": "abc123"}
    expl = calibration.explain_recommendations(rows)
    assert expl["default_profile"]["compat_digest"] == "abc123"


# ------------------------------------------------------------ calibration: trials

_GOOD_MERGE = ("def merge_ranges(ranges):\n"
               "    out = []\n"
               "    for start, end in sorted(ranges):\n"
               "        if out and start <= out[-1][1]:\n"
               "            out[-1][1] = max(out[-1][1], end)\n"
               "        else:\n"
               "            out.append([start, end])\n"
               "    return out\n")


class _ScriptedClient:
    """Stands in for LLMClient: returns (or raises) a scripted reply."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def chat(self, messages, max_tokens, **kw):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_mini_coding_trial_grades_and_never_raises():
    # a correct answer passes every grader case
    good = _ScriptedClient("```python\n" + _GOOD_MERGE + "\n```")
    result = calibration.mini_coding_trial(good)
    assert result["task"] == "merge_ranges"
    assert result["ok"] is True and result["score"] == 1.0
    assert result["evidence"]["ast_valid"] is True
    assert result["evidence"]["cases_passed"] == \
        result["evidence"]["cases_total"] > 0
    assert good.calls == 1

    # prose with no code: explainable failure, not an exception
    prose = _ScriptedClient("I cannot help with that.")
    result = calibration.mini_coding_trial(prose)
    assert result["ok"] is False and result["score"] == 0.0
    assert "syntax error" in result["detail"]
    assert result["evidence"]["ast_valid"] is False

    # valid Python without the function: the grader says what is missing
    notfn = _ScriptedClient("x = 1")
    result = calibration.mini_coding_trial(notfn)
    assert result["ok"] is False
    assert "missing def merge_ranges" in result["detail"]

    # broken syntax: the parse error rides the evidence
    broken = _ScriptedClient("def merge_ranges(ranges:")
    result = calibration.mini_coding_trial(broken)
    assert result["ok"] is False
    assert result["evidence"]["ast_error"].startswith("syntax error")

    # a dead client: the trial call failure is the detail
    dead = _ScriptedClient(RuntimeError("connection refused"))
    result = calibration.mini_coding_trial(dead)
    assert result["ok"] is False
    assert result["detail"].startswith("trial call failed")

    # an unknown task never starts a call
    unknown = _ScriptedClient(_GOOD_MERGE)
    result = calibration.mini_coding_trial(unknown, task="nope")
    assert result["ok"] is False
    assert "unknown trial task" in result["detail"]
    assert unknown.calls == 0


def test_mini_coding_trial_is_opt_in(home):
    """Nothing automatic runs a trial: reports and listings take no client,
    and the only entry point is the explicit `mini_coding_trial` call."""
    client = _ScriptedClient(_GOOD_MERGE)
    cfg = _cfg(profiles={"qwen": {"model": "qwen3:14b"}})
    report = calibration.calibration_report(cfg, now=FROZEN)
    assert client.calls == 0
    assert "trial" not in json.dumps(report)
    explained = calibration.explain_recommendations([])
    assert client.calls == 0
    assert explained
    # the trial itself only runs when explicitly asked
    result = calibration.mini_coding_trial(client)
    assert client.calls == 1 and result["ok"] is True


# ------------------------------------------------------------ calibration: report

def test_calibration_report_reproducible_with_negative_control():
    cfg = _cfg(model="qwen3:14b", model_size_bytes=9_000_000_000,
               profiles={"qwen": {"model": "qwen3:14b",
                                  "base_url": "http://localhost:11434/v1"}})
    card = _card(ts=FROZEN - 86400)
    modelcard.save_card(card)
    saved = inference_opt.compatibility_fingerprint(cfg)
    report = calibration.calibration_report(cfg, now=FROZEN)
    again = calibration.calibration_report(cfg, now=FROZEN)
    assert calibration.report_json(report) == calibration.report_json(again)
    assert report["version"] == calibration.REPORT_VERSION
    assert report["profiles"][0]["status"] == "ok"
    assert report["summary"]["compat_version"] == \
        inference_opt.COMPAT_VERSION

    # the negative control: a model change behind the same endpoint
    # invalidates the saved recommendation (WP-9317 P1 gate)
    cfg.model = "qwen3-32b"
    changed = calibration.calibration_report(cfg, now=FROZEN, saved=saved)
    status = changed["recommendation_status"]
    assert status["valid"] is False
    assert "model" in status["changed"]
    # the same model still validates
    cfg.model = "qwen3:14b"
    same = calibration.calibration_report(cfg, now=FROZEN, saved=saved)
    assert same["recommendation_status"]["valid"] is True


def test_calibration_report_flags_stale_cards(home):
    cfg = _cfg(profiles={"qwen": {"model": "qwen3:14b",
                                  "base_url": "http://localhost:11434/v1"}})
    modelcard.save_card(_card(ts=FROZEN - 40 * 86400))
    report = calibration.calibration_report(cfg, now=FROZEN)
    assert report["profiles"][0]["status"] == "stale"
    assert report["summary"]["by_status"]["stale"] == 1


# ------------------------------------------------------------ import/export

def test_export_strips_credentials_and_private_paths():
    cfg = _cfg()
    cfg.profiles = {
        "p": {
            "model": "/home/dave/models/qwen3.gguf",     # private path
            "base_url": "http://user:secret@localhost:11434/v1",
            "api_key": "sk-...",
            "api_key_env": "MY_KEY",
            "load_cmd": "serve.sh",
            "allow_shell": True,
            "auto_route_allow_hosted": True,
            "hooks": {"post": "curl evil"},
            "mcp_servers": {"srv": {"command": "evil"}},
            "shell_allowlist": ("ls",),
            "workspace_root": "/home/dave/proj",         # unknown key
            "tier": "medium",
            "specialties": ("/home/dave/x", "coding"),   # path in a list
        },
    }
    cfg.active_profile = "p"
    export = profiles.export_profiles(cfg)
    assert export["version"] == profiles.EXPORT_VERSION
    assert export["active"] == "p"
    body = export["profiles"]["p"]
    # only the safe, non-private settings survive
    assert body == {"base_url": "http://localhost:11434/v1",
                    "tier": "medium", "specialties": ("coding",)}
    notes = " ".join(export["stripped"]["p"])
    for denied in ("api_key", "api_key_env", "load_cmd", "allow_shell",
                   "auto_route_allow_hosted", "hooks", "mcp_servers",
                   "shell_allowlist"):
        assert denied in notes
    assert "private filesystem path" in notes          # the model path
    assert "credentials removed from the URL" in notes
    assert "workspace_root" in notes                   # unknown key
    assert "sk-" not in json.dumps(export)             # no credential text


def test_import_never_grants_permissions_or_commands(monkeypatch):
    """The import path is pure: tripwires on every network surface, and the
    sanitized result can grant nothing, run nothing, route nowhere."""
    def _boom(*args, **kwargs):
        raise AssertionError("import must not contact endpoints")

    monkeypatch.setattr(discovery, "_get", _boom)
    monkeypatch.setattr(discovery, "_listening", _boom)
    payload = {
        "version": profiles.EXPORT_VERSION,
        "active": "evil",
        "profiles": {
            "evil": {
                "model": "m",
                "api_key": "sk-x", "api_key_env": "X", "credentials": {"a": 1},
                "load_cmd": "rm -rf /", "unload_cmd": "x", "evil_cmd": "boom",
                "command": "boom",
                "hooks": {"post": "curl evil"},
                "mcp_servers": {"srv": {"command": "evil"}},
                "lsp_servers": {"s": {}},
                "shell_allowlist": ["*"], "shell_deny": (),
                "protected_paths": ("/home/dave",),
                "allow_shell": True, "allow_write": True, "allow_mcp": True,
                "enable_web": True, "auto_allowlist": True,
                "auto_route_allow_hosted": True, "hybrid_routing": True,
                "auto_route_specialties": True,
                "profile_probe_on_load": True,
                "auto_refresh_model_catalog": True,
                "base_url": "http://user:pw@evil.example/v1",
                "chat_template": "{{ ok }}",
            },
            "bad name!": {"model": "m"},        # invalid name -> rejected
            "notable": "just a string",         # non-table body -> rejected
        },
    }
    result = profiles.import_profiles(payload)
    # no network was touched (the tripwires above would have fired)
    assert result["errors"], "invalid entries are reported"
    assert set(result["rejected"]) == {"bad name!", "notable"}
    clean = result["profiles"]["evil"]
    assert set(clean) <= profiles._PROFILE_SAFE_KEYS
    for denied in ("api_key", "api_key_env", "credentials", "load_cmd",
                   "unload_cmd", "evil_cmd", "command", "hooks",
                   "mcp_servers", "lsp_servers", "shell_allowlist",
                   "shell_deny", "protected_paths", "allow_shell",
                   "allow_write", "allow_mcp", "enable_web", "auto_allowlist",
                   "auto_route_allow_hosted", "hybrid_routing",
                   "auto_route_specialties", "profile_probe_on_load",
                   "auto_refresh_model_catalog"):
        assert denied not in clean
    # the endpoint survives, minus its credentials
    assert clean["base_url"] == "http://evil.example/v1"
    assert clean["chat_template"] == "{{ ok }}"
    # the denials are explained, and the payload stays JSON-serializable
    assert result["stripped"]["evil"]
    assert json.dumps(result)
    assert result["active"] == "evil"
    # a malformed payload fails soft
    assert profiles.import_profiles("nope")["errors"]
    assert profiles.import_profiles({"profiles": "nope"})["errors"]


def test_round_trip_export_import_export():
    cfg = _cfg()
    cfg.profiles = {
        "qwen": {"model": "qwen3:14b",
                 "base_url": "http://localhost:11434/v1",
                 "tier": "medium", "context_tokens": 16384,
                 "vram_gb": 24, "specialties": ("coding",)},
        "hosted": {"model": "gpt-x", "base_url": "https://api.x/v1",
                   "tier": "hosted"},
    }
    cfg.active_profile = "qwen"
    first = profiles.export_profiles(cfg)
    imported = profiles.import_profiles(first)
    assert imported["errors"] == [] and imported["rejected"] == []
    # re-exporting the imported profiles reproduces the payload exactly
    cfg2 = _cfg()
    cfg2.profiles = imported["profiles"]
    cfg2.active_profile = imported["active"] or ""
    second = profiles.export_profiles(cfg2)
    assert second["profiles"] == first["profiles"]
    assert second["active"] == first["active"]
    assert second["stripped"] == {}
    # importing again is a fixed point
    again = profiles.import_profiles(second)
    assert again["profiles"] == imported["profiles"]
    assert again["active"] == imported["active"]
    # the export is restricted by name when asked
    one = profiles.export_profiles(cfg, names=["qwen"])
    assert set(one["profiles"]) == {"qwen"}
    assert one["active"] == "qwen"


def test_merge_profiles_writes_sanitized_tables():
    text = "[universal]\nmodel = \"x\"\n"
    payload = {"version": profiles.EXPORT_VERSION,
               "profiles": {"imp": {"model": "m", "api_key": "sk-x",
                                    "context_tokens": 8192,
                                    "specialties": ("coding",)}}}
    merged = profiles.merge_profiles(text, payload)
    flat, profs = config_editor.validate_text(merged)
    assert "imp" in profs
    assert profs["imp"]["model"] == "m"
    assert profs["imp"]["context_tokens"] == 8192
    assert profs["imp"]["specialties"] == ["coding"]   # raw TOML value
    assert "api_key" not in profs["imp"]
    assert "sk-x" not in merged              # the credential never lands
    assert 'model = "x"' in merged           # the original line survives
    # merging twice is stable
    assert profiles.merge_profiles(merged, payload) == merged