"""Versioned protocol conformance fixture and runner.

The fixture (``tests/fixtures/rpc_conformance_v052.json``) is the single
source of truth shared by the Python SDK tests and the optional Node test under
``sdks/js/test/``. It pins the protocol version, the capability keys, and one
canonical frame sequence per method, including permission round-trips,
invalid-JSON framing and EOF flush.

``run_fixture`` replays those request lines against any process that speaks
Pedacito JSONL-RPC (the real ``python -m pedacito rpc`` or the offline fake
server below) and compares the observed frames. ``run_client_conformance``
drives the high-level SDK object instead, checking that typed results match the
same fixture. Neither path needs a model server or the network.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Iterable

from .. import fileio, rpc as rpc_mod

__all__ = [
    "FAKE_SERVER_SOURCE",
    "compare_frames",
    "fake_server_argv",
    "load_fixture",
    "run_client_conformance",
    "run_fixture",
    "validate_fixture",
    "write_fake_server",
]

FIXTURE_SCHEMA = 1


# --------------------------------------------------------------------------
# fixture loading and structural validation
# --------------------------------------------------------------------------

def load_fixture(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def validate_fixture(fixture: dict[str, Any],
                     expected_version: str | None = None) -> list[str]:
    """Structural errors in ``fixture``; empty list means valid."""
    errors: list[str] = []
    version = expected_version or rpc_mod.PROTOCOL_VERSION
    if fixture.get("schema_version") != FIXTURE_SCHEMA:
        errors.append(f"schema_version must be {FIXTURE_SCHEMA}")
    if fixture.get("protocol_version") != version:
        errors.append(
            f"protocol_version is {fixture.get('protocol_version')!r}, "
            f"expected {version!r}")
    capabilities = fixture.get("capabilities")
    if not isinstance(capabilities, list) or "sdk_conformance" not in capabilities:
        errors.append("capabilities must list 'sdk_conformance'")
    else:
        unknown = sorted(set(capabilities) - set(rpc_mod.CAPABILITIES))
        if unknown:
            errors.append(f"fixture names unknown capabilities: {unknown}")
        if not set(rpc_mod.CAPABILITIES) <= set(capabilities):
            errors.append("fixture omits capabilities the server advertises")
    cases = fixture.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("cases must be a non-empty list")
        return errors
    names: set[str] = set()
    for index, case in enumerate(cases):
        where = f"cases[{index}]"
        if not isinstance(case, dict):
            errors.append(f"{where} is not an object")
            continue
        name = str(case.get("name") or "")
        if not name:
            errors.append(f"{where} has no name")
        elif name in names:
            errors.append(f"duplicate case name {name!r}")
        names.add(name)
        request = case.get("request")
        raw = case.get("raw")
        if not isinstance(request, dict) and not isinstance(raw, str):
            errors.append(f"{where} needs a request object or a raw string")
        if isinstance(request, dict) and not str(request.get("method") or ""):
            errors.append(f"{where} request has no method")
        expect = case.get("expect", [])
        kinds = case.get("expect_kinds", [])
        if not isinstance(expect, list):
            errors.append(f"{where}.expect must be a list")
        if not isinstance(kinds, list):
            errors.append(f"{where}.expect_kinds must be a list")
        if not expect and not kinds and not case.get("expect_error"):
            errors.append(f"{where} has no expectation")
        if not isinstance(case.get("expect_error", False), bool):
            errors.append(f"{where}.expect_error must be a boolean")
        if not isinstance(case.get("eof", False), bool):
            errors.append(f"{where}.eof must be a boolean")
        elif case.get("eof") and index != len(cases) - 1:
            errors.append(f"{where}: an eof case must be last (stdin closes)")
        permission = case.get("permission")
        if permission is not None:
            if not isinstance(permission, dict):
                errors.append(f"{where}.permission must be an object")
            elif not str(permission.get("decision") or ""):
                errors.append(f"{where}.permission needs a decision")
    sdk = fixture.get("sdk")
    if not isinstance(sdk, dict) or not sdk:
        errors.append("sdk expectations are missing")
    return errors


# --------------------------------------------------------------------------
# frame comparison
# --------------------------------------------------------------------------

def compare_frames(expected: Any, actual: Any) -> bool:
    """True when ``actual`` contains every value ``expected`` names.

    Object expectations are subset matches (extra server keys such as
    ``t``/``req_id`` are allowed); list expectations require the same length
    and order. This keeps the fixture focused on the contract, not incidental
    timestamps.
    """
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and compare_frames(value, actual[key])
                   for key, value in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        return all(compare_frames(e, a) for e, a in zip(expected, actual))
    return expected == actual


def _kinds_in_order(expected: Iterable[str],
                    actual: list[dict[str, Any]]) -> bool:
    wanted = list(expected)
    cursor = 0
    for frame in actual:
        if cursor < len(wanted) and frame.get("kind") == wanted[cursor]:
            cursor += 1
    return cursor == len(wanted)


def _check_case(case: dict[str, Any],
                frames: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    name = case.get("name") or "<unnamed>"
    expect_error = bool(case.get("expect_error", False))
    responses = [f for f in frames if f.get("kind") == "rpc_response"]
    terminal = responses[-1] if responses else None
    if terminal is None:
        errors.append(f"{name}: no rpc_response terminal frame")
    elif expect_error and terminal.get("ok") is not False:
        errors.append(f"{name}: expected an error frame, got ok={terminal.get('ok')}")
    elif not expect_error and terminal.get("ok") is not True:
        errors.append(f"{name}: expected ok=true, got {terminal.get('error')!r}")
    kinds = case.get("expect_kinds") or []
    if kinds and not _kinds_in_order(kinds, frames):
        errors.append(
            f"{name}: expected kinds {kinds} in order; saw "
            f"{[f.get('kind') for f in frames]}")
    expected_frames = case.get("expect") or []
    cursor = 0
    for expected in expected_frames:
        while cursor < len(frames) and not compare_frames(expected,
                                                         frames[cursor]):
            cursor += 1
        if cursor >= len(frames):
            errors.append(f"{name}: missing expected frame {expected!r}")
            break
        cursor += 1
    return errors


# --------------------------------------------------------------------------
# offline fake server (same wire, zero model/network)
# --------------------------------------------------------------------------

FAKE_SERVER_SOURCE = r'''
"""Minimal Pedacito JSONL-RPC server used by the conformance suite."""
import json
import sys

VERSION = sys.argv[1] if len(sys.argv) > 1 else "0.5.2"
CAPABILITIES = {
    "sessions": True,
    "event_seq_replay": True,
    "permission_session_keyed": True,
    "policy_engine": True,
    "sdk_conformance": True,
}
DECISIONS = ("allow_once", "allow_run", "allow_always", "always_allow", "deny")
pending = None
eof_pending = None
reply_seq = 0


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def result_frame(req_id, reply, summary=None):
    payload = {
        "reply": reply,
        "applied": False,
        "changed": [],
        "edits": [],
        "blockers": [],
        "ok": True,
        "steps": 1,
        "tests_ok": None,
        "cost": {"calls": 1, "seconds": 0.01},
        "session": "fake-1",
    }
    payload.update(summary or {})
    frame = {"kind": "result", "id": req_id, "req_id": str(req_id)}
    frame.update(payload)
    return frame


def response(req_id, method, *, result=None, error=None):
    frame = {"kind": "rpc_response", "id": req_id, "method": method,
             "ok": error is None}
    if error is not None:
        frame["error"] = str(error)
    else:
        frame["result"] = result if result is not None else {"ok": True}
    return frame


def finish(req_id, method, reply, summary=None):
    emit(result_frame(req_id, reply, summary))
    emit(response(req_id, method, result={"reply": reply,
                                          "applied": False,
                                          "changed": []}))


for raw in sys.stdin:
    text = raw.strip()
    if not text:
        continue
    try:
        msg = json.loads(text)
    except ValueError as exc:
        emit(response(None, None, error="invalid JSON: %s" % exc))
        continue
    if not isinstance(msg, dict):
        emit(response(None, None, error="request must be a JSON object"))
        continue
    req_id = msg.get("id")
    method = str(msg.get("method") or msg.get("op") or "")
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}

    if method == "hello":
        emit(response(req_id, method, result={
            "protocol_version": VERSION, "capabilities": CAPABILITIES}))
    elif method == "status":
        emit(response(req_id, method, result={
            "profile": "fake", "model": "fake-model", "tier": "small",
            "busy": False, "protocol_version": VERSION,
            "capabilities": CAPABILITIES}))
    elif method == "ask":
        task = str(params.get("task") or "")
        if task == "needs permission":
            pending = {
                "req_id": req_id,
                "reply": "permission:allow_once",
            }
            emit({
                "kind": "permission_request", "id": req_id,
                "req_id": str(req_id), "request_id": "perm-1",
                "turn_id": 1, "category": "shell", "key": "ls",
                "action_summary": "run ls", "detail": "ls -la",
                "risk_level": "medium", "reason": "read the directory",
                "setting_key": "", "decision_vocabulary": list(DECISIONS),
                "timeout_seconds": 5.0,
            })
        elif task == "eof":
            eof_pending = req_id
        else:
            if params.get("events", True):
                emit({"kind": "step", "id": req_id, "req_id": str(req_id),
                      "t": 0.1, "action": "read"})
            finish(req_id, method, "all done")
    elif method == "permission_reply":
        decision = str(params.get("decision") or "")
        rid = str(params.get("request_id") or "")
        if pending is None:
            emit(response(req_id, method,
                          error="no pending permission request"))
        elif decision not in DECISIONS:
            emit(response(req_id, method, error="invalid decision"))
        else:
            reply_seq += 1
            emit(response(req_id, method,
                          result={"request_id": rid, "decision": decision}))
            waiting = pending
            pending = None
            finish(waiting["req_id"], "ask", "permission:" + decision)
    elif method == "explain":
        question = str(params.get("question") or params.get("task") or "")
        reply = "about " + question
        emit({"kind": "reply", "id": req_id, "req_id": str(req_id),
              "reply": reply})
        emit(response(req_id, method, result={"reply": reply}))
    elif method == "steer":
        emit(response(req_id, method, result={"queued": True}))
    elif method == "cancel":
        emit(response(req_id, method,
                      result={"cancelled": True, "active": False}))
    elif method == "consolidate":
        emit(response(req_id, method, result={"summary": "handoff"}))
    elif method == "switch_profile":
        emit(response(req_id, method, result={
            "profile": str(params.get("profile") or ""),
            "kind": str(params.get("kind") or "main")}))
    elif method == "usage":
        emit(response(req_id, method, result={
            "schema_version": 1,
            "contract": "wp9619.usage-report.v1",
            "identity": {
                "ledger_revision": 0,
                "freshness": "fresh",
                "query": {"scope": str(params.get("scope") or "session"),
                          "timezone": str(params.get("timezone") or "UTC")},
                "timezone_reporting": str(params.get("timezone") or "UTC"),
                "enforcement_timezone": "UTC",
            },
            "coverage": {"dispatched_attempts": 0, "complete": 0,
                         "partial": 0, "missing": 0},
            "summary": {"known_cost": {"amount_usd": 0.0,
                                       "amount_micro_usd": 0,
                                       "currency": "USD"},
                        "cumulative": {"prompt_tokens": 0,
                                       "completion_tokens": 0,
                                       "total_tokens": 0,
                                       "evidence": "exact"}},
            "detail": {"attempts": [], "adjustments": [],
                       "rollups": {}, "own": {}, "inclusive": {},
                       "unattributed": [], "lineage": {}},
            "rule_counters": {"schema": "wp9619.rule-counters.v1",
                              "revision": 0, "counters": {}},
            "headroom": {"status": "unavailable", "amount_usd": None,
                         "amount_micro_usd": None},
            "statement_comparison": None,
            "warnings": [],
        }))
    else:
        emit(response(req_id, method, error="unknown method %r" % method))

if eof_pending is not None:
    finish(eof_pending, "ask", "eof flushed")
'''


def write_fake_server(path: str | Path) -> Path:
    """Write the offline fake server script and return its path."""
    dest = Path(path)
    fileio.write(dest, FAKE_SERVER_SOURCE.lstrip())
    return dest


def fake_server_argv(path: str | Path, version: str | None = None) -> list[str]:
    argv = [sys.executable, str(path)]
    if version:
        argv.append(str(version))
    return argv


# --------------------------------------------------------------------------
# raw wire replay
# --------------------------------------------------------------------------

def run_fixture(fixture: dict[str, Any], *, argv: list[str],
                cwd: str | Path | None = None,
                timeout: float = 30.0) -> dict[str, Any]:
    """Replay every fixture case against ``argv`` and report mismatches."""
    errors = validate_fixture(fixture)
    if errors:
        return {"ok": False, "errors": errors, "cases": []}
    proc = subprocess.Popen(
        list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", bufsize=1, shell=False,
        cwd=str(cwd) if cwd else None)
    lines: "queue.Queue[str | None]" = queue.Queue()

    def _pump():
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=_pump, daemon=True, name="conformance-out").start()
    case_reports: list[dict[str, Any]] = []
    case_errors: list[str] = []
    frame_timeout = min(5.0, max(0.5, float(timeout)))

    def send(obj: Any) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def read_frame() -> dict[str, Any] | None:
        try:
            item = lines.get(timeout=frame_timeout)
        except queue.Empty:
            return None
        if item is None:
            lines.put(None)
            return None
        return json.loads(item)

    try:
        for case in fixture["cases"]:
            name = case.get("name") or "<unnamed>"
            request = case.get("request")
            raw = case.get("raw")
            eof = bool(case.get("eof", False))
            if isinstance(raw, str):
                assert proc.stdin is not None
                proc.stdin.write(raw if raw.endswith("\n") else raw + "\n")
                proc.stdin.flush()
                req_id = None
            else:
                send(request)
                req_id = request.get("id")
            frames: list[dict[str, Any]] = []
            permission = case.get("permission") or {}
            answered = False
            if eof:
                assert proc.stdin is not None
                proc.stdin.close()
            while True:
                frame = read_frame()
                if frame is None:
                    break
                frames.append(frame)
                if (permission and not answered
                        and frame.get("kind") == "permission_request"):
                    send({"id": "conformance-permission-reply",
                          "method": "permission_reply",
                          "params": {"request_id": frame.get("request_id"),
                                     "decision": permission.get("decision")}})
                    answered = True
                    continue
                if (frame.get("kind") == "rpc_response"
                        and (req_id is None or frame.get("id") == req_id)):
                    break
            case_problems = _check_case(case, frames)
            case_errors.extend(case_problems)
            case_reports.append({
                "name": name,
                "ok": not case_problems,
                "frames": [f.get("kind") for f in frames],
            })
    finally:
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
    return {"ok": not case_errors, "errors": case_errors,
            "cases": case_reports, "returncode": proc.returncode}


# --------------------------------------------------------------------------
# high-level SDK conformance
# --------------------------------------------------------------------------

def run_client_conformance(client: Any,
                           fixture: dict[str, Any]) -> dict[str, Any]:
    """Drive a started synchronous ``PedacitoClient`` against the fixture.

    The async client is covered by the same fixture in the tests with an
    ``asyncio.run`` wrapper; this helper stays synchronous so it can run on
    any event-loop policy without importing asyncio into the SDK's public
    surface.
    """
    spec = fixture.get("sdk") or {}
    errors: list[str] = []
    seen: dict[str, Any] = {}
    hello = client.start() if not getattr(client, "hello_result", None) \
        else client.hello_result
    version = str(hello.get("protocol_version") or "")
    if version != spec.get("protocol_version", fixture.get("protocol_version")):
        errors.append(f"hello protocol_version {version!r} does not match fixture")
    caps = hello.get("capabilities") or {}
    if not caps.get("sdk_conformance"):
        errors.append("hello capabilities omit sdk_conformance")
    status = client.status()
    seen["status_busy"] = status.get("busy")
    if status.get("busy") is not False:
        errors.append("status did not report busy=false")
    ask = client.ask(spec.get("ask_task", "hello"))
    seen["ask_reply"] = ask.reply
    if ask.reply != spec.get("ask_reply", "all done"):
        errors.append(f"ask reply {ask.reply!r} does not match fixture")
    if not isinstance(ask.changed, tuple):
        errors.append("AskResult.changed is not a tuple")
    question = spec.get("explain_question", "auth")
    reply = client.explain(question)
    seen["explain_reply"] = reply
    expected_explain = spec.get("explain_reply") or f"about {question}"
    if reply != expected_explain:
        errors.append(f"explain reply {reply!r} does not match fixture")
    steer = client.steer("focus")
    if not steer.get("queued"):
        errors.append("steer did not report queued=true")
    profile = spec.get("profile", "fast")
    switch = client.switch_profile(profile)
    if switch.get("profile") != profile:
        errors.append("switch_profile did not echo the profile")
    consolidated = client.consolidate()
    expected_summary = spec.get("consolidate_summary", "handoff")
    if consolidated.get("summary") != expected_summary:
        errors.append("consolidate did not return the fixture summary")
    cancel = client.cancel()
    if not cancel.get("cancelled"):
        errors.append("cancel did not report cancelled=true")
    try:
        usage = client.usage(scope="session", timezone="UTC")
        usage_dict = usage.to_dict() if hasattr(usage, "to_dict") else dict(usage)
        seen["usage_contract"] = usage_dict.get("contract")
        if usage_dict.get("contract") != "wp9619.usage-report.v1":
            errors.append("usage did not return the versioned usage report")
        if usage_dict.get("schema_version") != 1:
            errors.append("usage schema_version is not 1")
    except Exception as exc:
        if "unknown method" not in str(exc):
            errors.append(f"usage request failed: {exc}")
    return {"ok": not errors, "errors": errors, "seen": seen}
