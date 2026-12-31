"""WP-9905B (Slice 6C): Security Mode LAN scan, baselines, redaction, consent.

Deterministic and offline-first contract tests for the authorized LAN surface
(``pedacito.security_lan``), the frozen zero-network local scanner
(``pedacito.security_mode``), the GUI/TUI/CLI wiring and the harness
regressions that shipped with the slice:

1.  Expired loopback TLS fixture (openssl-generated expired self-signed cert,
    loopback-only TLS server in a daemon thread) -> ``lan_tls_expired`` (high)
    and ``lan_tls_self_signed`` (medium); plus a deterministic injected
    ``tls_probe`` weak-protocol (TLSv1.1) -> ``lan_tls_weak_protocol`` (high).
2.  Scope gate: loopback allowed without confirm; private/Tailscale require
    ``confirm_scope=True``; public refused even confirmed; ``offline=True``
    makes zero network calls and never invokes injected probes.
3.  Open port / banner / unauthenticated admin / local LLM endpoint discovery
    with injected probe/banner_probe/http_probe (Ollama 11434, admin 8080).
4.  Baseline persistence with strict 0o600 mode and ``diff_baselines`` covering
    new/removed hosts, newly opened/closed ports, changed certs and
    new/resolved/unchanged findings.
5.  Zero auto-remediation: plan is preview-only; ``apply_remediation`` refuses
    without consent (executor spy never called), applies only explicit
    ``action_ids`` with consent+executor, and is preview-only without an
    executor; the CLI never applies anything.
6.  Redaction/export: hostnames, private IPs (incl. the ``IP:port`` regression)
    and secrets are deterministically replaced with ``[IP-n]``/``[HOST-n]``/
    secret markers; export requires consent and writes 0o600 redacted files;
    hosted review never sends without consent+sender.
7.  ``security_mode`` zero-network guarantee: ``network_calls == 0`` and a
    source-import audit (no socket/ssl/urllib/http.client/requests/httpx).
8.  Severity ranking, EN/ES risk explanations and text-report ordering.
9.  Seven-locale catalog parity for the new LAN/baseline/export/review keys.
10. Wiring: real CLI entrypoint exits, GUI route registry + ``security.js``
    endpoint/consent markers, TUI handler presence.
11. Harness regressions: native ``reasoning_content`` carriage,
    ``ensure_openai_reasoning_content``, effort collapse for toggle-only
    profiles, reserve-profile prose never becoming Turn-0 workers, and the
    GUI explicit-resume gate.

All fixtures use temp dirs, loopback-only sockets and injected probes; no
external network is contacted.
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import threading
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import security, security_lan, security_mode  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

# New catalog keys introduced for WP-9905B (GUI LAN modal, TUI security
# subcommands, CLI diff/export/remediation help). Every catalog must ship all.
NEW_LAN_KEYS = (
    # GUI
    "gui.securityMode.lan_title",
    "gui.securityMode.lan_scan",
    "gui.securityMode.severity",
    "gui.securityMode.evidence",
    "gui.securityMode.risk",
    "gui.securityMode.remediation",
    "gui.securityMode.remediation_preview",
    "gui.securityMode.remediation_consent",
    "gui.securityMode.remediation_apply",
    "gui.securityMode.remediation_note",
    "gui.securityMode.baseline_title",
    "gui.securityMode.baseline_save",
    "gui.securityMode.baseline_diff",
    "gui.securityMode.diff_new_hosts",
    "gui.securityMode.diff_new_ports",
    "gui.securityMode.diff_changed_certs",
    "gui.securityMode.diff_resolved",
    "gui.securityMode.diff_none",
    "gui.securityMode.export_title",
    "gui.securityMode.export_preview",
    "gui.securityMode.export_redacted",
    "gui.securityMode.export_consent",
    "gui.securityMode.export_run",
    "gui.securityMode.hosted_review",
    "gui.securityMode.hosted_review_preview",
    "gui.securityMode.hosted_review_consent",
    "gui.securityMode.hosted_review_decline",
    "gui.securityMode.hosted_review_declined",
    "gui.securityMode.no_auto_remediation",
    "gui.securityMode.remediate",
    "gui.securityMode.remediating",
    "gui.securityMode.applied_none",
    "gui.securityMode.consent_required",
    # TUI
    "tui.security.lan_help",
    "tui.security.diff_help",
    "tui.security.export_help",
    "tui.security.remediation_help",
    "tui.security.review_help",
    "tui.security.diff_none",
    "tui.security.export_refused",
    "tui.security.export_done",
    "tui.security.consent_required",
    # CLI
    "cli.security.diff.help",
    "cli.security.export.help",
    "cli.security.remediation.help",
)

# The eight LAN security endpoints the GUI must expose.
GUI_LAN_ENDPOINTS = (
    "/api/security/lan-scan",
    "/api/security/lan-diff",
    "/api/security/remediation-preview",
    "/api/security/remediate",
    "/api/security/export-preview",
    "/api/security/export",
    "/api/security/hosted-review-preview",
    "/api/security/hosted-review",
)


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


def _forbid_network_probe(*args, **kwargs):
    raise AssertionError(
        "security_lan must never invoke a probe in offline mode")


# ------------------------------------------------------- expired TLS fixture --

def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _generate_expired_cert(tmp_path: Path) -> tuple[Path, Path]:
    """Expired self-signed cert via openssl; skip the test when unavailable."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available for the expired-cert fixture")
    cert = tmp_path / "expired-cert.pem"
    key = tmp_path / "expired-key.pem"
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert),
        "-subj", "/CN=pedacito-wp9905b-expired",
        "-not_before", "20200101000000Z", "-not_after", "20200102000000Z",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as exc:
        pytest.skip(f"openssl cert generation unavailable: {exc}")
    if proc.returncode != 0 or not cert.exists() or not key.exists():
        pytest.skip(
            "openssl could not generate an expired cert "
            f"(rc={proc.returncode}): {proc.stderr.decode('utf-8', 'replace')[:200]}")
    return cert, key


def test_expired_loopback_tls_fixture_is_flagged_high_and_self_signed(
        tmp_path):
    """A loopback TLS server presenting an expired self-signed certificate is
    detected as lan_tls_expired (high) + lan_tls_self_signed (medium)."""
    cert, key = _generate_expired_cert(tmp_path)
    port = _free_loopback_port()

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(8)
    server.settimeout(0.25)
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                tls = ctx.wrap_socket(conn, server_side=True)
                try:
                    tls.recv(64)
                except OSError:
                    pass
                tls.close()
            except Exception:
                try:
                    conn.close()
                except OSError:
                    pass
        try:
            server.close()
        except OSError:
            pass

    thread = threading.Thread(target=_serve, daemon=True,
                              name="wp9905b-expired-tls")
    thread.start()
    try:
        report = security_lan.scan_lan(
            ["127.0.0.1"], offline=False, timeout=0.5, ports=[port])
    finally:
        stop.set()
        thread.join(timeout=3)
        if thread.is_alive():  # pragma: no cover - defensive
            pytest.fail("expired-TLS fixture server did not shut down")

    assert report["ok"] is True
    assert report["offline"] is False
    assert report["hosts"][0]["ports"] == [port]
    by_id = {str(f.get("id")): f for f in report["findings"]}
    assert "lan_tls_expired" in by_id
    assert by_id["lan_tls_expired"]["severity"] == "high"
    assert "lan_tls_self_signed" in by_id
    assert by_id["lan_tls_self_signed"]["severity"] == "medium"
    cert_info = report["hosts"][0]["tls"][str(port)]
    assert cert_info.get("expired") is True
    assert cert_info.get("self_signed") is True


def test_injected_weak_protocol_probe_is_flagged_high():
    """Deterministic tls_probe: a sub-TLS1.2 protocol is a high finding."""
    report = security_lan.scan_lan(
        ["127.0.0.1"], offline=False, ports=[8443],
        probe=lambda host, port: port == 8443,
        tls_probe=lambda host, port: {
            "protocol": "TLSv1.1", "cipher": "RC4-SHA",
            "expired": False, "self_signed": False,
            "fingerprint": "ab" * 32,
            "not_after": "Jan  1 00:00:00 2030 GMT",
            "subject": "CN=pedacito-test", "issuer": "CN=pedacito-test-ca",
        })
    assert report["ok"] is True
    by_id = {str(f.get("id")): f for f in report["findings"]}
    assert "lan_tls_weak_protocol" in by_id
    assert by_id["lan_tls_weak_protocol"]["severity"] == "high"
    # A modern protocol is never flagged weak.
    report_ok = security_lan.scan_lan(
        ["127.0.0.1"], offline=False, ports=[8443],
        probe=lambda host, port: port == 8443,
        tls_probe=lambda host, port: {
            "protocol": "TLSv1.3", "cipher": "TLS_AES_256_GCM_SHA384",
            "expired": False, "self_signed": False,
            "fingerprint": "cd" * 32,
            "not_after": "Jan  1 00:00:00 2030 GMT",
            "subject": "CN=a", "issuer": "CN=b",
        })
    ids = {str(f.get("id")) for f in report_ok["findings"]}
    assert "lan_tls_weak_protocol" not in ids


# ------------------------------------------------------------------ scope -----

def test_loopback_target_allowed_without_confirmation():
    assert security_lan.validate_lan_targets(["127.0.0.1"]) == ["127.0.0.1"]
    assert security_lan.validate_lan_targets(["localhost"]) == ["localhost"]
    # Multi-target strings are split and validated too.
    assert security_lan.validate_lan_targets("127.0.0.1, ::1") == [
        "127.0.0.1", "::1"]


def test_private_and_tailscale_targets_require_explicit_confirmation():
    for target in ("192.168.1.5", "10.0.0.5", "172.16.4.4", "100.64.0.7"):
        with pytest.raises(security_mode.SecurityScopeError) as excinfo:
            security_lan.validate_lan_targets([target])
        assert "confirmation" in str(excinfo.value).lower()
        assert security_lan.validate_lan_targets(
            [target], confirm_scope=True) == [target]
    # *.ts.net hostnames are in-scope but still need confirmation.
    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets(["printer.ts.net"])
    assert security_lan.validate_lan_targets(
        ["printer.ts.net"], confirm_scope=True) == ["printer.ts.net"]
    # Private CIDRs require confirmation as well.
    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets(["192.168.1.0/24"])
    assert security_lan.validate_lan_targets(
        ["192.168.1.0/24"], confirm_scope=True) == ["192.168.1.0/24"]


def test_public_targets_refused_even_with_confirmation():
    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets(["8.8.8.8"], confirm_scope=True)
    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets(["example.com"], confirm_scope=True)
    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets([])
    # scan_lan converts the refusal into an honest refused report (no raise).
    report = security_lan.scan_lan(["8.8.8.8"], confirm_scope=True)
    assert report["ok"] is False
    assert report["refused"] is True
    assert "8.8.8.8" in str(report.get("error") or "")
    assert report["network_calls"] == 0


def test_offline_scan_makes_zero_network_calls_and_never_invokes_probes():
    calls: list = []

    def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("offline scan must not invoke probes")

    report = security_lan.scan_lan(
        ["127.0.0.1"], offline=True,
        probe=_spy, tls_probe=_spy, banner_probe=_spy, http_probe=_spy)
    assert report["ok"] is True
    assert report["offline"] is True
    assert report["network_calls"] == 0
    assert calls == []
    assert report["hosts"] == []
    offline_findings = [f for f in report["findings"]
                        if f.get("id") == "lan_scan_offline"]
    assert len(offline_findings) == 1
    assert offline_findings[0]["status"] == "skipped"
    assert offline_findings[0]["severity"] == "info"


# ---------------------------------------------------- injected probe scans ----

def test_open_ports_banners_and_unauthenticated_endpoints_discovered():
    """Ollama 11434 / admin 8080 open + unauthenticated HTTP -> high findings;
    plain open port 22 with a banner is inventoried as info."""
    report = security_lan.scan_lan(
        ["127.0.0.1"], offline=False, ports=[22, 8080, 11434],
        probe=lambda host, port: port in (22, 8080, 11434),
        tls_probe=lambda host, port: None,
        banner_probe=lambda host, port: (
            "SSH-2.0-OpenSSH_9.6" if port == 22 else ""),
        http_probe=lambda host, port, scheme: (
            {"status": 200, "unauthenticated": True,
             "body_preview": '{"models": [{"name": "llama3"}]}'}
            if port in (8080, 11434) else
            {"status": 401, "unauthenticated": False, "body_preview": ""}))
    assert report["ok"] is True
    host = report["hosts"][0]
    assert host["ports"] == [22, 8080, 11434]
    assert host["banners"]["22"] == "SSH-2.0-OpenSSH_9.6"
    by_id = {}
    for finding in report["findings"]:
        by_id.setdefault(str(finding.get("id")), []).append(finding)
    # Local LLM port open -> high (port-based discovery).
    llm_open = by_id.get("lan_local_llm_exposed", [])
    assert len(llm_open) == 1
    assert llm_open[0]["severity"] == "high"
    assert "11434" in llm_open[0]["title"]
    # Unauthenticated admin/dev endpoint -> high.
    admin = by_id.get("lan_unauthenticated_admin", [])
    assert len(admin) == 1
    assert admin[0]["severity"] == "high"
    assert "8080" in admin[0]["title"]
    # Unauthenticated Ollama endpoint -> high.
    llm_unauth = by_id.get("lan_unauthenticated_llm", [])
    assert len(llm_unauth) == 1
    assert llm_unauth[0]["severity"] == "high"
    assert "11434" in llm_unauth[0]["title"]
    # Plain SSH port stays an informational open-port finding.
    plain = by_id.get("lan_open_port", [])
    assert any("22" in str(f.get("title")) for f in plain)
    assert all(f["severity"] == "info" for f in plain)
    # Authenticated (401) endpoints are never flagged unauthenticated.
    assert report["summary"]["high"] >= 3


def test_sensitive_service_port_is_high():
    report = security_lan.scan_lan(
        ["127.0.0.1"], offline=False, ports=[5432],
        probe=lambda host, port: port == 5432,
        tls_probe=lambda host, port: None)
    by_id = {str(f.get("id")): f for f in report["findings"]}
    assert "lan_exposed_sensitive_service" in by_id
    assert by_id["lan_exposed_sensitive_service"]["severity"] == "high"
    assert "5432" in by_id["lan_exposed_sensitive_service"]["title"]


# --------------------------------------------- baseline persistence + diff ----

def _diff_old_report() -> dict:
    return {
        "ok": True, "mode": "lan", "offline": False,
        "scope": ["192.168.1.5"],
        "hosts": [
            {"host": "192.168.1.5", "ports": [22, 80],
             "tls": {"443": {"fingerprint": "aa", "expired": False,
                             "self_signed": False}}},
            {"host": "192.168.1.9", "ports": [22], "tls": {}},
        ],
        "findings": [
            {"id": "f1", "severity": "high", "category": "network",
             "title": "open port 22", "detail": "ssh exposed",
             "status": "warning"},
        ],
    }


def _diff_new_report() -> dict:
    return {
        "ok": True, "mode": "lan", "offline": False,
        "scope": ["192.168.1.5", "10.0.0.5"],
        "hosts": [
            {"host": "192.168.1.5", "ports": [22, 8080],
             "tls": {"443": {"fingerprint": "bb", "expired": True,
                             "self_signed": True}}},
            {"host": "10.0.0.5", "ports": [22], "tls": {}},
        ],
        "findings": [
            {"id": "f1", "severity": "high", "category": "network",
             "title": "open port 22", "detail": "ssh exposed",
             "status": "warning"},
            {"id": "f2", "severity": "medium", "category": "tls",
             "title": "expired cert", "detail": "cert expired",
             "status": "warning"},
        ],
    }


def test_baseline_saved_with_strict_0600_mode_and_roundtrip(tmp_path):
    path = tmp_path / "nested" / "baseline.json"
    saved = security_lan.save_baseline(_diff_new_report(), path)
    assert Path(saved) == path
    if os.name != "nt":
        mode = stat.S_IMODE(Path(saved).stat().st_mode)
        assert mode == 0o600
    loaded = security_lan.load_baseline(path)
    assert loaded == _diff_new_report()
    # Missing/invalid baselines load as None, never raise.
    assert security_lan.load_baseline(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert security_lan.load_baseline(bad) is None
    # Default path is under ~/.config/pedacito/.
    default = security_lan.default_baseline_path()
    assert default.name == "security-lan-baseline.json"
    assert ".config" in default.parts and "pedacito" in default.parts


def test_diff_baselines_catches_every_change_category():
    diff = security_lan.diff_baselines(_diff_old_report(), _diff_new_report())
    assert set(diff) == {
        "new_hosts", "removed_hosts", "newly_opened_ports", "closed_ports",
        "changed_certs", "new_findings", "resolved_findings", "unchanged",
    }
    # New host 10.0.0.5 appears; departed host 192.168.1.9 is removed.
    assert [h["host"] for h in diff["new_hosts"]] == ["10.0.0.5"]
    assert [h["host"] for h in diff["removed_hosts"]] == ["192.168.1.9"]
    # Per-host port deltas: 8080 opened on the old host; 80 closed; the new
    # host's 22 counts as newly observed for that host.
    opened = {(e["host"], e["port"]) for e in diff["newly_opened_ports"]}
    assert ("192.168.1.5", 8080) in opened
    assert ("10.0.0.5", 22) in opened
    closed = {(e["host"], e["port"]) for e in diff["closed_ports"]}
    assert closed == {("192.168.1.5", 80)}
    # Certificate rotation on 192.168.1.5:443 is reported with changed fields.
    assert len(diff["changed_certs"]) == 1
    cert_change = diff["changed_certs"][0]
    assert cert_change["host"] == "192.168.1.5"
    assert cert_change["port"] == 443
    fields = set(cert_change.get("fields") or cert_change["changes"])
    assert {"fingerprint", "expired", "self_signed"} <= fields
    # Finding multiset diff: f2 new, f1 unchanged, nothing resolved yet.
    assert [f["id"] for f in diff["new_findings"]] == ["f2"]
    assert [f["id"] for f in diff["resolved_findings"]] == []
    assert [f["id"] for f in diff["unchanged"]] == ["f1"]
    # Resolved: drop f1 entirely and it moves to resolved_findings.
    emptied = dict(_diff_new_report(), findings=[])
    diff2 = security_lan.diff_baselines(_diff_old_report(), emptied)
    assert [f["id"] for f in diff2["resolved_findings"]] == ["f1"]
    assert diff2["new_findings"] == []
    assert diff2["unchanged"] == []


def test_scan_and_diff_saves_baseline_and_reports_first_scan(tmp_path):
    path = tmp_path / "auto-baseline.json"
    result = security_lan.scan_and_diff(
        ["127.0.0.1"], offline=True, baseline_path=path,
        ports=[8080], probe=lambda host, port: False)
    assert result["ok"] is True
    assert result["first_scan"] is True
    assert result["saved"] is True
    assert Path(result["baseline_path"]) == path
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Second run diffs against the saved baseline: the offline finding is
    # unchanged (deterministic identity), nothing new appears.
    result2 = security_lan.scan_and_diff(
        ["127.0.0.1"], offline=True, baseline_path=path,
        ports=[8080], probe=lambda host, port: False)
    assert result2["first_scan"] is False
    assert [f["id"] for f in result2["diff"]["unchanged"]] == [
        "lan_scan_offline"]
    assert result2["diff"]["new_findings"] == []


# --------------------------------------------------------- remediation gate ---

def _remediation_report() -> dict:
    finding = security_lan._make_finding(
        "lan_open_port_1", "high", "network",
        "Open TCP port: 127.0.0.1:8080", "detail one",
        "Bind to loopback.\nRun `ufw deny 8080` if unused.",
        evidence="127.0.0.1:8080/tcp open", host="127.0.0.1", port=8080)
    finding2 = security_lan._make_finding(
        "lan_tls_expired_1", "medium", "tls",
        "Expired TLS certificate", "detail two", "Renew the certificate.",
        evidence="cert expired", host="127.0.0.1", port=443)
    return {"ok": True, "mode": "lan", "offline": False,
            "scope": ["127.0.0.1"], "hosts": [],
            "findings": [finding, finding2], "checks": [],
            "network_calls": 0, "summary": {}}


def test_build_remediation_plan_is_consent_gated_preview():
    actions = security_lan.build_remediation_plan(_remediation_report())
    assert len(actions) == 2
    for action in actions:
        assert action["requires_consent"] is True
        assert action["applied"] is False
        assert action["manual_steps"]
        assert action["id"].startswith("remediate-")
    first = actions[0]
    assert first["finding_id"] == "lan_open_port_1"
    # Backticked commands are surfaced as the command preview.
    assert first["command_preview"] == "ufw deny 8080"
    # Non-dict reports yield an empty plan, never a crash.
    assert security_lan.build_remediation_plan(None) == []
    assert security_lan.build_remediation_plan({"findings": "nope"}) == []


def test_apply_remediation_refuses_without_consent_and_never_calls_executor():
    calls: list = []

    def _executor(action):
        calls.append(action)
        return {"ok": True}

    actions = security_lan.build_remediation_plan(_remediation_report())
    result = security_lan.apply_remediation(
        actions, consent=False, executor=_executor)
    assert result["ok"] is False
    assert result["refused"] is True
    assert result["applied"] == []
    assert result["mutated"] is False
    assert calls == []


def test_apply_remediation_with_consent_applies_only_selected_ids():
    calls: list = []

    def _executor(action):
        calls.append(action["id"])
        return {"ok": True}

    actions = security_lan.build_remediation_plan(_remediation_report())
    selected = actions[0]["id"]
    result = security_lan.apply_remediation(
        actions, consent=True, executor=_executor, action_ids=[selected])
    assert result["ok"] is True
    assert result["applied"] == [selected]
    assert result["mutated"] is True
    assert calls == [selected]
    # Consent without explicit action ids selects nothing (safe default).
    calls.clear()
    result_none = security_lan.apply_remediation(
        actions, consent=True, executor=_executor)
    assert result_none["applied"] == []
    assert result_none["mutated"] is False
    assert calls == []


def test_apply_remediation_without_executor_is_preview_only():
    actions = security_lan.build_remediation_plan(_remediation_report())
    result = security_lan.apply_remediation(actions, consent=True)
    assert result["ok"] is True
    assert result["preview_only"] is True
    assert result["applied"] == []
    assert result["mutated"] is False
    assert result["network_calls"] == 0
    assert len(result["preview"]) == 2


def test_cli_remediate_is_preview_only_and_never_applies(capsys):
    from pedacito import cli
    # Seed an in-process latest report deterministically (offline, loopback).
    security_lan.scan_lan(["127.0.0.1"], offline=True)
    capsys.readouterr()
    code = cli.main(["security", "remediate", "--json"])
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert payload["preview_only"] is True
    assert payload["applied"] == []
    assert payload["mutated"] is False
    assert payload["actions"]
    assert all(a["requires_consent"] for a in payload["actions"])
    # Even with --consent the CLI runs no executor: still preview-only.
    capsys.readouterr()
    code = cli.main(["security", "remediate", "--consent", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["applied"] == []
    assert payload["mutated"] is False
    assert payload["preview_only"] is True


# ------------------------------------------------------ redaction / export ----

def _secret_report() -> dict:
    return {
        "ok": True, "mode": "lan", "offline": False,
        "scope": ["prompt.ts.net", "router.lan"],
        "hosts": [{
            "host": "prompt.ts.net", "address": "192.168.1.5",
            "address_kind": "private", "ports": [8080],
            "services": [],
            "banners": {"8080": "admin at 127.0.0.1:8080 api_key=supersecret"},
            "tls": {},
        }],
        "findings": [{
            "id": "f1", "severity": "high", "category": "web",
            "title": "Unauthenticated admin on router.lan",
            "detail": ("Bearer abc123secret accepted; see "
                       "https://user:pass@router.lan/admin; "
                       "password: hunter2; peer 10.0.0.5:22"),
            "remediation": "Bind to loopback.",
            "status": "warning",
            "evidence": "127.0.0.1:8080 open",
        }],
        "checks": [], "network_calls": 3,
        "summary": {"critical": 0, "high": 1, "medium": 0, "low": 0,
                    "info": 0, "total": 1, "skipped": 0},
    }


_REDACT_FORBIDDEN = (
    "prompt.ts.net", "router.lan", "192.168.1.5", "127.0.0.1", "10.0.0.5",
    "abc123secret", "supersecret", "hunter2", "user:pass",
)


def test_redact_report_for_export_removes_hosts_ips_and_secrets():
    redacted = security_lan.redact_report_for_export(_secret_report())
    text = json.dumps(redacted, ensure_ascii=False)
    for raw in _REDACT_FORBIDDEN:
        assert raw not in text, f"raw secret leaked into redacted export: {raw}"
    # Deterministic [IP-n] / [HOST-n] labels replace the raw tokens.
    assert "[IP-" in text
    assert "[HOST-" in text
    # Secret patterns carry the canonical marker / credential redaction.
    assert security.REDACTED_SECRET in text or "<REDACTED_SECRET>" in text
    assert "[REDACTED_CREDENTIALS]" in text
    meta = redacted.get("redaction") or {}
    assert meta.get("applied") is True
    assert meta.get("ips_replaced", 0) >= 3
    assert meta.get("hosts_replaced", 0) >= 2
    # Original report is untouched (deep copy).
    original = _secret_report()
    assert original["hosts"][0]["address"] == "192.168.1.5"
    # extra_secrets are honored too.
    extra = security_lan.redact_report_for_export(
        {"detail": "value needle-extra-42 here"},
        extra_secrets=["needle-extra-42"])
    assert "needle-extra-42" not in json.dumps(extra)


def test_redaction_is_deterministic_and_handles_ip_port_regression():
    report = _secret_report()
    first = json.dumps(security_lan.redact_report_for_export(report),
                       ensure_ascii=False, sort_keys=True)
    second = json.dumps(security_lan.redact_report_for_export(report),
                       ensure_ascii=False, sort_keys=True)
    assert first == second
    redacted = security_lan.redact_report_for_export(report)
    # Regression: an IP immediately followed by ":port" is still redacted
    # (e.g. "127.0.0.1:8080" -> "[IP-n]:8080"), not left raw.
    evidence = redacted["findings"][0]["evidence"]
    assert "127.0.0.1" not in evidence
    assert evidence.startswith("[IP-")
    assert ":8080" in evidence
    banner = redacted["hosts"][0]["banners"]["8080"]
    assert "127.0.0.1" not in banner
    assert "[IP-" in banner


def test_export_requires_consent_and_writes_0600_redacted_file(tmp_path):
    report = _secret_report()
    out = tmp_path / "export.json"
    # No consent -> refused, nothing written.
    refused = security_lan.export_report(report, consent=False, out_path=out)
    assert refused["ok"] is False
    assert refused["refused"] is True
    assert refused["written"] is False
    assert refused["network_calls"] == 0
    assert not out.exists()
    # Unredacted export is refused unless allow_raw is explicit.
    raw_refused = security_lan.export_report(
        report, redacted=False, consent=True, out_path=out)
    assert raw_refused["refused"] is True
    assert not out.exists()
    # Consent + redaction writes a strict 0o600 redacted file.
    result = security_lan.export_report(
        report, consent=True, out_path=out, format="json")
    assert result["ok"] is True
    assert result["written"] is True
    assert result["redacted"] is True
    assert result["network_calls"] == 0
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    content = out.read_text(encoding="utf-8")
    for raw in _REDACT_FORBIDDEN:
        assert raw not in content, f"raw secret in exported file: {raw}"
    parsed = json.loads(content)
    assert parsed.get("redaction", {}).get("applied") is True


def test_hosted_review_refuses_without_consent_and_never_calls_sender():
    calls: list = []

    def _sender(payload):
        calls.append(payload)
        return {"ok": True}

    report = _secret_report()
    # No consent -> refusal, zero network calls, sender never invoked.
    result = security_lan.request_hosted_review(
        report, consent=False, sender=_sender)
    assert result["ok"] is False
    assert result["refused"] is True
    assert result["sent"] is False
    assert result["network_calls"] == 0
    assert calls == []
    # Consent but no sender -> honest refusal with a redacted preview only.
    no_sender = security_lan.request_hosted_review(report, consent=True)
    assert no_sender["refused"] is True
    assert no_sender["sent"] is False
    assert no_sender["network_calls"] == 0
    preview_text = json.dumps(no_sender.get("preview") or {})
    for raw in _REDACT_FORBIDDEN:
        assert raw not in preview_text
    # Consent + sender -> sends the redacted preview exactly once.
    sent = security_lan.request_hosted_review(
        report, consent=True, sender=_sender)
    assert sent["ok"] is True
    assert sent["sent"] is True
    assert sent["network_calls"] == 1
    assert len(calls) == 1
    sent_text = json.dumps(calls[0], ensure_ascii=False)
    for raw in _REDACT_FORBIDDEN:
        assert raw not in sent_text


# --------------------------------------------- security_mode zero network -----

def test_local_security_scan_reports_zero_network_calls(tmp_path):
    report = security_mode.run_local_security_scan(home=tmp_path)
    assert report["ok"] is True
    assert report["network_calls"] == 0
    assert report["offline"] is True
    assert report["mode"] == "local"
    # run_scan/run_security_scan are the same frozen entry points.
    assert security_mode.run_scan is security_mode.run_local_security_scan
    assert security_mode.run_security_scan is security_mode.run_local_security_scan


def test_security_mode_source_has_no_network_imports_or_usage():
    """Static audit: security_mode.py must never import or reference a
    network client (socket/ssl/urllib/http.client/requests/httpx)."""
    source = (ROOT / "pedacito" / "security_mode.py").read_text(
        encoding="utf-8")
    tree = ast.parse(source)
    forbidden_roots = {"socket", "ssl", "urllib", "http", "requests", "httpx"}
    bad_imports: list[str] = []
    used_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in forbidden_roots:
                    bad_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in forbidden_roots:
                bad_imports.append(node.module or "<relative>")
        elif isinstance(node, ast.Name):
            used_names.add(node.id)
    assert bad_imports == []
    assert not (used_names & forbidden_roots)
    # The zero-network contract is explicit in the report shape too.
    report = security_mode.run_local_security_scan(home=Path("/nonexistent"))
    assert report["network_calls"] == 0


# ------------------------------------------- severity ranking and EN/ES -------

def test_severity_ranking_and_labels():
    assert security_mode.SEVERITIES == (
        "critical", "high", "medium", "low", "info")
    assert security_lan.SEVERITY_ORDER == (
        "critical", "high", "medium", "low", "info")
    assert security_mode.severity_label("critical") == "Critical"
    assert security_mode.severity_label("high") == "High"
    assert security_mode.severity_label("medium") == "Medium"
    assert security_mode.severity_label("low") == "Low"
    assert security_mode.severity_label("info") == "Info"
    # Unknown/empty severities degrade to Info, never raise.
    assert security_mode.severity_label("bogus") == "Info"
    assert security_mode.severity_label("") == "Info"


def test_findings_carry_english_and_spanish_risk_explanations():
    finding = security_lan._make_finding(
        "lan_tls_expired_x", "high", "tls", "Expired cert", "detail",
        "Renew it.", evidence="notAfter 2020", risk_kind="tls_expired",
        host="127.0.0.1", port=443)
    assert "expired" in finding["risk_en"].lower()
    assert "caducado" in finding["risk_es"].lower()
    assert finding["risk_en"] != finding["risk_es"]
    assert "expired" in security_lan.explain_finding(finding, "en").lower()
    assert "caducado" in security_lan.explain_finding(finding, "es").lower()
    # A finding without risk keys falls back to detail/title honestly.
    plain = {"title": "t", "detail": "d"}
    assert security_lan.explain_finding(plain, "en") == "d"
    assert security_lan.explain_finding(plain, "es") == "d"
    assert security_lan.explain_finding("raw", "en") == "raw"


def test_render_lan_text_report_orders_critical_before_info():
    critical = security_lan._make_finding(
        "c", "critical", "web", "critical thing", "d", "r",
        evidence="e", risk_kind="tls_expired", host="h", port=443)
    high = security_lan._make_finding(
        "h", "high", "network", "high thing", "d", "r", evidence="e")
    info = security_lan._make_finding(
        "i", "info", "network", "info thing", "d", "r", evidence="e")
    report = {"ok": True, "mode": "lan", "offline": False, "scope": [],
              "hosts": [], "findings": [info, critical, high], "checks": [],
              "network_calls": 0, "summary": {}, "generated_at": ""}
    text = security_lan.render_lan_text_report(report)
    i_crit = text.index("[Critical]")
    i_high = text.index("[High]")
    i_info = text.index("[Info]")
    assert i_crit < i_high < i_info
    # English and Spanish renderings both carry localized risk lines.
    assert "Risk:" in text
    es_text = security_lan.render_lan_text_report(report, lang="es")
    assert "Riesgo:" in es_text
    # Non-dict input degrades gracefully.
    assert security_lan.render_lan_text_report("plain") == "plain"


# ------------------------------------------------------------ locale parity ---

def test_seven_locale_catalogs_have_identical_key_sets():
    catalogs = {code: _catalog(code) for code in CODES}
    base = set(catalogs["en"])
    for code in CODES:
        assert set(catalogs[code]) == base, (
            f"{code} catalog key set diverges from en")


def test_new_lan_keys_present_and_nonempty_in_every_locale():
    for code in CODES:
        catalog = _catalog(code)
        for key in NEW_LAN_KEYS:
            assert key in catalog, f"{code} missing {key}"
            value = catalog[key]
            assert isinstance(value, str) and value.strip(), (
                f"{code}:{key} must be a non-empty string")


def test_new_lan_key_placeholders_match_across_locales():
    for key in NEW_LAN_KEYS:
        expected = set(_PLACEHOLDER.findall(_catalog("en")[key]))
        for code in CODES:
            actual = set(_PLACEHOLDER.findall(_catalog(code)[key]))
            assert actual == expected, (
                f"{code}:{key} placeholders {actual} != en {expected}")


# ------------------------------------------------------------------ wiring ----

def test_cli_local_scan_json_exits_zero(capsys):
    from pedacito import cli
    capsys.readouterr()
    code = cli.main(["security", "scan", "--local", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["ok"] is True
    assert report["network_calls"] == 0
    assert report["mode"] == "local"


def test_cli_public_target_refused_exit_two(capsys):
    from pedacito import cli
    capsys.readouterr()
    code = cli.main(["security", "scan", "--targets", "8.8.8.8",
                     "--confirm-scope", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 2
    assert report["ok"] is False
    assert report["refused"] is True


def test_cli_export_without_consent_refused_exit_two(capsys, tmp_path):
    from pedacito import cli
    capsys.readouterr()
    # Explicit missing baseline keeps the run deterministic and HOME-free.
    code = cli.main(["security", "export", "--json", "--baseline",
                     str(tmp_path / "missing.json")])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["refused"] is True
    assert payload["written"] is False


def test_cli_diff_without_baseline_reports_honestly(capsys, tmp_path,
                                                    monkeypatch):
    from pedacito import cli
    # Isolate from any real ~/.config baseline and in-process latest report.
    monkeypatch.setenv("HOME", str(tmp_path))
    security_lan.clear_latest_report()
    capsys.readouterr()
    code = cli.main(["security", "diff", "--json"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    payload = json.loads(out)
    if code == 1:
        assert payload["ok"] is False
        assert "scan" in str(payload.get("error") or "").lower()
    else:
        # A diff payload must still carry the honest structured keys.
        assert {"new_hosts", "closed_ports", "changed_certs"} <= set(payload)


def test_cli_spec_registers_security_actions():
    from pedacito import cli
    parser = cli.build_parser("en")
    for action in ("scan", "diff", "export", "remediate"):
        args = parser.parse_args(["security", action, "--json"])
        assert args.security_action == action
    args = parser.parse_args(
        ["security", "remediate", "--consent", "--action-ids", "rid-1"])
    assert args.consent is True
    assert args.action_ids == ["rid-1"]


def test_gui_routes_registered_and_lan_scan_handles_baseline():
    from pedacito.gui import routes
    from pedacito.gui.routes import settings
    post_routes = set(routes._ROUTE_ORDER.get("POST", ()))
    for endpoint in GUI_LAN_ENDPOINTS:
        assert endpoint in post_routes, f"GUI route missing: {endpoint}"
    # The lan-scan route persists baselines through save_baseline.
    lan_scan_src = inspect.getsource(settings._security_lan_scan)
    assert "save_baseline" in lan_scan_src
    assert "scan_lan" in lan_scan_src
    # Consent gates are present in the mutating routes.
    remediate_src = inspect.getsource(settings._security_remediate)
    assert "consent" in remediate_src
    assert "apply_remediation" in remediate_src
    export_src = inspect.getsource(settings._security_export)
    assert "consent" in export_src
    assert "export_report" in export_src
    review_src = inspect.getsource(settings._security_hosted_review)
    assert "consent" in review_src
    assert "request_hosted_review" in review_src


def test_gui_security_js_has_all_endpoints_and_consent_gates():
    js = (ROOT / "pedacito" / "gui" / "static" / "views" / "security.js"
          ).read_text(encoding="utf-8")
    for endpoint in GUI_LAN_ENDPOINTS:
        assert endpoint in js, f"security.js missing endpoint {endpoint}"
    # Every mutating action is consent-gated in the frontend.
    assert js.count("consent: true") >= 3
    assert "consent_required" in js
    assert "no_auto_remediation" in js
    assert "remediation_consent" in js
    assert "export_consent" in js
    assert "hosted_review_consent" in js


def test_tui_security_handlers_present():
    from pedacito.tui.commands import CommandsMixin
    expected = {
        "_security_lan": ("scan_lan",),
        "_security_diff": ("load_baseline", "diff_baselines"),
        "_security_export": ("export_report",),
        "_security_remediate": ("build_remediation_plan", "apply_remediation"),
        "_security_review": ("request_hosted_review",),
    }
    for method, markers in expected.items():
        assert hasattr(CommandsMixin, method), f"TUI handler missing: {method}"
        source = inspect.getsource(getattr(CommandsMixin, method))
        for marker in markers:
            assert marker in source, (
                f"{method} does not reference {marker}")


# ------------------------------------------------------- harness regressions --

def test_native_assistant_message_always_carries_reasoning_content():
    from pedacito import interleaved
    turn = interleaved.ModelTurn(
        content="working", reasoning="provider reasoning text",
        from_text=False)
    calls = [interleaved.ToolCall(id="c1", name="grep",
                                  arguments={"pattern": "x"})]
    message = interleaved._assistant_message(turn, calls, "native")
    assert message["role"] == "assistant"
    assert isinstance(message["reasoning_content"], str)
    assert message["reasoning_content"] == "provider reasoning text"
    assert len(message["tool_calls"]) == 1
    fn = message["tool_calls"][0]["function"]
    assert fn["name"] == "grep"
    assert json.loads(fn["arguments"]) == {"pattern": "x"}
    # Synthetic turns without reasoning still carry the (empty) field.
    synthetic = interleaved.ModelTurn(content="", from_text=False)
    message2 = interleaved._assistant_message(synthetic, [], "native")
    assert message2["reasoning_content"] == ""


def test_ensure_openai_reasoning_content_patches_only_missing_tool_calls():
    from pedacito import transport_openai
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "grep", "arguments": "{}"}}]},
        {"role": "assistant", "tool_calls": [{"id": "c2"}],
         "reasoning_content": "keep me"},
        {"role": "assistant", "tool_calls": [{"id": "c3"}],
         "reasoning_content": None},
        {"role": "assistant", "content": "plain answer"},
    ]
    original_snapshot = json.dumps(messages, sort_keys=True, default=str)
    out = transport_openai.ensure_openai_reasoning_content(messages)
    # The caller's list is never mutated.
    assert json.dumps(messages, sort_keys=True, default=str) == \
        original_snapshot
    # Missing/None reasoning_content on assistant tool-call messages is
    # patched with an empty string.
    assert out[1]["reasoning_content"] == ""
    assert out[3]["reasoning_content"] == ""
    # Existing values are preserved untouched.
    assert out[2]["reasoning_content"] == "keep me"
    # Non-assistant and assistant-without-tool_calls entries are identical.
    assert out[0] is messages[0]
    assert out[4] is messages[4]
    assert "reasoning_content" not in out[4]
    # translate_messages runs end-to-end on unpatched input without raising.
    instructions, items = transport_openai.translate_messages(messages)
    assert isinstance(items, list)
    assert any(item.get("type") == "function_call" for item in items)


def test_toggle_only_profiles_collapse_effort_and_keep_exact_validation():
    from pedacito import delegation_plan as dp
    toggle = ("off", "on")
    assert dp._collapse_effort_to_levels("high", toggle) == "on"
    assert dp._collapse_effort_to_levels("medium", toggle) == "on"
    assert dp._collapse_effort_to_levels("low", toggle) == "on"
    assert dp._collapse_effort_to_levels("off", toggle) == "off"
    assert dp._collapse_effort_to_levels("none", toggle) == "off"
    # Profiles with a larger level set keep exact values (no collapsing).
    larger = ("off", "low", "high")
    assert dp._collapse_effort_to_levels("high", larger) == "high"
    assert dp._collapse_effort_to_levels("medium", larger) == "medium"
    # _resolve_thinking_effort maps toggle-only efforts and validates the rest.
    body_toggle = {"supported_thinking_levels": ["off", "on"]}
    ok, err, effective = dp._resolve_thinking_effort(
        None, body_toggle, "qwen-toggle", "", "", "high")
    assert (ok, err, effective) == (True, "", "on")
    ok, err, effective = dp._resolve_thinking_effort(
        None, body_toggle, "qwen-toggle", "", "", "none")
    assert (ok, err, effective) == (True, "", "off")
    # A larger-level profile rejects "medium" exactly as before.
    ok, err, effective = dp._resolve_thinking_effort(
        None, {"supported_thinking_levels": list(larger)},
        "glm", "", "", "medium")
    assert ok is False
    assert "does not support" in err
    assert effective == "medium"
    ok, err = dp._check_thinking_effort(
        None, {"supported_thinking_levels": list(larger)}, "glm", "", "",
        "high")
    assert (ok, err) == (True, "")


def test_reserve_profiles_in_prose_never_become_turn0_workers():
    from pedacito import config as config_mod
    from pedacito.loop import planner
    cfg = config_mod.Config()
    cfg.profiles = {
        "ergo-1_0": {"model": "ergo-1.0", "labels": ["reserve"]},
        "qwen4-max": {"model": "qwen4-max", "labels": ["escalation"]},
    }
    cfg.roles = {"escalate": "ergo-1_0", "fallback": "qwen4-max"}
    cfg.active_profile = "glm-default"
    cfg.allow_subagents = True
    text = ("Fix the typo in the README. Use the default model. If this is "
            "a hard-bug, escalate to ergo-1_0; qwen4-max is the reserve "
            "fallback model if needed.")
    # The prose genuinely mentions both profiles...
    refs = planner._mentioned_profile_refs(text, cfg)
    assert "ergo-1_0" in refs
    assert "qwen4-max" in refs
    # ...but reserve/escalation prose must never attach a Turn-0 plan.
    plan = planner.maybe_attach_delegation_plan(text, cfg)
    assert plan is None
    assert getattr(cfg, "_delegation_plan", None) is None
    # Control: an explicit multi-model delegation directive still attaches a
    # roster (the gate is reserve-prose specific, not "always None").
    cfg2 = config_mod.Config()
    cfg2.profiles = {
        "glm-5_3-flash": {"model": "glm-5.3-flash",
                          "base_url": "http://127.0.0.1:8001/v1"},
        "deepseek-flash": {"model": "ds",
                           "base_url": "http://127.0.0.1:8002/v1"},
    }
    cfg2.active_profile = "glm-5_3-flash"
    cfg2.allow_subagents = True
    cfg2.allow_write = True
    plan2 = planner.maybe_attach_delegation_plan(
        "Delegate implementation: slice A on glm-5_3-flash-high edits "
        "src/a.py, slice B on deepseek-flash edits src/b.py, in parallel.",
        cfg2)
    assert plan2 is not None
    workers = list(getattr(plan2, "workers", ()) or ())
    assert len(workers) >= 2
    worker_profiles = {
        str(getattr(getattr(w, "profile", None), "profile_name", ""))
        for w in workers
    }
    assert worker_profiles  # resolved roster, not empty shells


def test_gui_resume_requires_explicit_action_and_never_auto_starts():
    from pedacito.gui import core, jobs
    state = core.State("wp9905b-resume-probe", load_global_threads=False)
    # The state object itself gates resume behind an explicit action.
    assert state.resume_requires_explicit_action is True
    assert state.resumable_run is None
    descriptor = state.resumable_run_state()
    assert descriptor["requires_explicit_action"] is True
    assert descriptor["available"] is False
    # /api/state-style status exposes the same gate without auto-starting.
    status = state.status()
    assert status["resume_requires_explicit_action"] is True
    assert status["resumable_run"]["requires_explicit_action"] is True
    assert status["resumable_run"]["available"] is False
    assert state.job is None  # nothing was auto-dispatched
    # Implicit resume calls are no-ops.
    assert jobs.resume_pending_run(explicit=False) is None
    # Explicit resume without a stored accepted request also spawns nothing.
    assert jobs.resume_pending_run(state, explicit=True) is None
    assert state.job is None
    # The GUI route is wired to the explicit gate and refuses implicit calls.
    from pedacito.gui import server as gui_server
    assert "/api/run/resume" in gui_server.POST_ROUTES
    handler = gui_server.POST_ROUTES["/api/run/resume"]
    code, body = handler({}, {})
    assert code == 400
    assert body["ok"] is False
    assert body["requires_explicit_action"] is True


# ================= Appendix: supplementary contract coverage ==================
#
# The tests below complete the WP-9905B contract: CLI success paths
# (diff/export/scan --save-baseline), GUI handler behaviour (consent
# refusals + redacted successes), TUI end-to-end consent gates that render
# the catalog strings, the remaining harness pins (reasoning re-attach,
# translate_messages wiring, public thinking resolvers, implicit-resume call
# site audit), locale help-string anchors and the last security_lan edges.

# ------------------------------------------------------- CLI success paths ----

def test_cli_security_scan_lan_offline_saves_0600_baseline(capsys, tmp_path):
    from pedacito import cli
    baseline = tmp_path / "cli-lan-baseline.json"
    security_lan.clear_latest_report()
    capsys.readouterr()
    code = cli.main(["security", "scan", "--lan", "--targets", "127.0.0.1",
                     "--offline", "--save-baseline", "--baseline",
                     str(baseline), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["ok"] is True
    assert report["mode"] == "lan"
    assert report["network_calls"] == 0
    assert report.get("baseline_saved") is True
    assert baseline.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(baseline.stat().st_mode) == 0o600


def test_cli_security_diff_with_baseline_and_input_success(capsys, tmp_path):
    from pedacito import cli
    old = _diff_old_report()
    new = _diff_new_report()
    baseline = tmp_path / "diff-baseline.json"
    security_lan.save_baseline(old, baseline)
    new_path = tmp_path / "diff-new.json"
    new_path.write_text(json.dumps(new), encoding="utf-8")
    capsys.readouterr()
    code = cli.main(["security", "diff", "--baseline", str(baseline),
                     "--input", str(new_path), "--json"])
    diff = json.loads(capsys.readouterr().out)
    assert code == 0
    assert [h["host"] for h in diff["new_hosts"]] == ["10.0.0.5"]
    assert [h["host"] for h in diff["removed_hosts"]] == ["192.168.1.9"]
    closed = {(e["host"], e["port"]) for e in diff["closed_ports"]}
    assert ("192.168.1.5", 80) in closed


def test_cli_security_export_with_consent_writes_redacted_file(capsys,
                                                              tmp_path):
    from pedacito import cli
    baseline = tmp_path / "export-baseline.json"
    security_lan.save_baseline(_secret_report(), baseline)
    out = tmp_path / "cli-export.json"
    capsys.readouterr()
    code = cli.main(["security", "export", "--baseline", str(baseline),
                     "--consent", "--out", str(out), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["ok"] is True
    assert result["written"] is True
    assert out.is_file()
    content = out.read_text(encoding="utf-8")
    for raw in _REDACT_FORBIDDEN:
        assert raw not in content, f"raw secret leaked to CLI export: {raw}"
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600


# --------------------------------------------------- GUI handler behaviour ----

def _gui_handler(endpoint):
    from pedacito.gui import server as gui_server
    return gui_server.POST_ROUTES[endpoint]


def test_gui_lan_scan_handler_refusals_and_offline_success():
    handler = _gui_handler("/api/security/lan-scan")
    code, body = handler({}, {"targets": ["8.8.8.8"], "confirm_scope": True})
    assert code == 403
    assert body["ok"] is False and body["refused"] is True
    code2, body2 = handler({}, {"targets": ["192.168.1.5"]})
    assert code2 == 403
    assert "confirm" in str(body2.get("detail") or "").lower()
    code3, body3 = handler({}, {"targets": ["127.0.0.1"], "offline": True})
    assert code3 == 200
    assert body3["ok"] is True
    assert body3["report"]["network_calls"] == 0


def test_gui_lan_diff_handler_diffs_supplied_baseline_and_report():
    handler = _gui_handler("/api/security/lan-diff")
    code, body = handler({}, {"baseline": _diff_old_report(),
                              "report": _diff_new_report()})
    assert code == 200
    assert body["ok"] is True
    assert [h["host"] for h in body["diff"]["new_hosts"]] == ["10.0.0.5"]
    assert [h["host"] for h in body["diff"]["removed_hosts"]] == \
        ["192.168.1.9"]


def test_gui_remediate_export_review_handlers_consent_gates():
    report = _secret_report()
    remediate = _gui_handler("/api/security/remediate")
    code, body = remediate({}, {"report": report})
    assert code == 403
    assert body["ok"] is False and body["refused"] is True
    assert body["mutated"] is False and body["applied"] == []
    # even with consent the route runs no executor: preview-only
    code, body = remediate({}, {"report": report, "consent": True})
    assert code == 200
    assert body["mutated"] is False
    assert body["applied"] == []

    export = _gui_handler("/api/security/export")
    code, body = export({}, {"report": report, "consent": False})
    assert code == 403
    assert body["refused"] is True and body["written"] is False
    assert body["network_calls"] == 0
    code, body = export({}, {"report": report, "consent": True,
                             "format": "json"})
    assert code == 200
    assert body["ok"] is True
    payload_text = json.dumps(body["payload"], ensure_ascii=False)
    for raw in _REDACT_FORBIDDEN:
        assert raw not in payload_text

    review = _gui_handler("/api/security/hosted-review")
    code, body = review({}, {"report": report})
    assert code == 403
    assert body["sent"] is False and body["network_calls"] == 0
    # consented but no sender configured: honest refusal, still zero calls
    code, body = review({}, {"report": report, "consent": True})
    assert body["sent"] is False
    assert body["network_calls"] == 0


def test_gui_preview_endpoints_return_redacted_payloads():
    report = _secret_report()
    preview = _gui_handler("/api/security/export-preview")
    code, body = preview({}, {"report": report})
    assert code == 200
    assert body["redacted"] is True
    preview_text = json.dumps(body["preview"], ensure_ascii=False)
    for raw in _REDACT_FORBIDDEN:
        assert raw not in preview_text

    review_preview = _gui_handler("/api/security/hosted-review-preview")
    code, body = review_preview({}, {"report": report})
    assert code == 200
    assert body["network_calls"] == 0
    assert body["redacted"] is True

    remediation_preview = _gui_handler("/api/security/remediation-preview")
    code, body = remediation_preview({}, {"report": report})
    assert code == 200
    assert body["ok"] is True
    assert body["actions"]
    assert all(a["requires_consent"] is True for a in body["actions"])


# -------------------------------------------------- TUI behavioural wiring ----

def _tui_session(tmp_path):
    import io
    from pedacito.config import Config
    from pedacito.tui import TuiSession
    return TuiSession(tmp_path, Config(check_for_updates=False),
                      headless=True, stdin=io.StringIO(""),
                      stdout=io.StringIO())


def test_tui_security_dispatches_new_subcommands_to_handlers(tmp_path):
    session = _tui_session(tmp_path)
    try:
        seen: list[str] = []
        for name in ("_security_lan", "_security_diff", "_security_export",
                     "_security_remediate", "_security_review"):
            def _spy(rest, _name=name):
                seen.append(_name)
            setattr(session, name, _spy)
        for line in ("/security lan --targets 127.0.0.1",
                     "/security diff --json",
                     "/security export --out e.json",
                     "/security remediate --preview",
                     "/security review"):
            session.handle_line(line)
        assert seen == ["_security_lan", "_security_diff",
                        "_security_export", "_security_remediate",
                        "_security_review"]
    finally:
        session.close()


def test_tui_security_lan_refuses_public_target(tmp_path):
    session = _tui_session(tmp_path)
    try:
        session.handle_line("/security lan --targets 8.8.8.8")
        text = "\n".join(text for _role, text in session.transcript)
        assert "Scope refused for 8.8.8.8" in text
        assert "{target}" not in text      # the placeholder is really filled
    finally:
        session.close()


def test_tui_export_and_remediate_consent_gates_end_to_end(tmp_path):
    """The TUI renders the catalog consent strings: export refuses without
    --consent (nothing written), writes a redacted file with --consent;
    remediate never applies without an executor."""
    # Seed the in-process latest report deterministically (offline scan).
    security_lan.scan_lan(["127.0.0.1"], offline=True)
    session = _tui_session(tmp_path)
    try:
        # --- export without consent: refused, preview only, zero writes ---
        session.handle_line("/security export")
        text = "\n".join(text for _role, text in session.transcript)
        assert "Export refused: pass --consent to write the file" in text
        assert not (tmp_path / "security-export.json").exists()

        # --- export with consent: redacted 0o600 file written ---
        out = tmp_path / "tui-export.json"
        session.handle_line(f"/security export --out {out} --consent")
        text = "\n".join(text for _role, text in session.transcript)
        assert "Export written (redacted):" in text
        assert out.is_file()
        content = out.read_text(encoding="utf-8")
        for raw in _REDACT_FORBIDDEN:
            assert raw not in content, f"raw secret in TUI export: {raw}"

        # --- remediate without consent: consent_required, nothing applied --
        session.handle_line("/security remediate")
        text = "\n".join(text for _role, text in session.transcript)
        assert "Nothing was applied: pass --consent" in text
        assert "no automatic remediation" in text.lower() or \
            "No automatic remediation" in text

        # --- remediate with consent: still no executor -> zero mutations ---
        session.handle_line("/security remediate --consent")
        text = "\n".join(text for _role, text in session.transcript)
        assert "Applied 0 action(s)" in text
    finally:
        session.close()


def test_tui_help_lists_new_security_subcommands(tmp_path):
    import io
    from pedacito.config import Config
    from pedacito.tui import run_tui
    out = io.StringIO()
    code = run_tui(tmp_path, Config(check_for_updates=False), headless=True,
                   stdin=io.StringIO("/help\n/quit\n"), stdout=out)
    assert code == 0
    text = out.getvalue()
    # the headless transcript truncates long help blocks, so pin the summary
    # line that lists every /security subcommand
    assert "/security [ack|gitignore|scan|lan|diff|export|remediate|review]" \
        in text
    assert "/security scan" in text


# ------------------------------------------------ harness regression extras ---

def test_transport_reattaches_reasoning_to_pure_tool_call_turn():
    from pedacito.llm.transports import base as transport_base

    class _Stub(transport_base._BaseTransportMixin):
        pass

    stub = _Stub()
    stub._reasoning_by_text = {}
    stub._responses_reasoning_by_text = {}
    stub.last_reasoning_items = []
    tool_calls = [{"id": "tc1", "type": "function",
                   "function": {"name": "task", "arguments": "{}"}}]
    stub._record_reasoning(
        "", "openai",
        [{"type": "reasoning_content", "text": "chain"}],
        "stored reasoning", tool_calls=tool_calls)
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": tool_calls}]
    attached = stub._attach_cached_reasoning_items(messages,
                                                   transport="openai")
    assert attached[0]["reasoning_content"] == "stored reasoning"


def test_translate_messages_routes_through_reasoning_content_guard(monkeypatch):
    from pedacito import transport_openai
    calls: list[int] = []
    original = transport_openai.ensure_openai_reasoning_content

    def spy(messages, **kwargs):
        calls.append(len(messages or []))
        return original(messages, **kwargs)

    monkeypatch.setattr(transport_openai, "ensure_openai_reasoning_content",
                        spy)
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": [{"id": "tc1", "type": "function",
                                 "function": {"name": "task",
                                              "arguments": "{}"}}]},
                {"role": "user", "content": "go"}]
    transport_openai.translate_messages(messages)
    assert calls, "translate_messages must route through the guard"


def test_thinking_spec_toggle_clamps_effort_aliases_to_on():
    from pedacito import thinking
    spec = thinking.ThinkingSpec(mode="toggle", levels=("off", "on"),
                                 default="on")
    assert spec.clamp_level("high") == "on"
    assert spec.clamp_level("medium") == "on"
    assert spec.clamp_level("low") == "on"
    assert spec.clamp_level("xhigh") == "on"
    assert spec.clamp_level("off") == "off"
    assert spec.clamp_level("none") == "off"
    assert spec.clamp_level("on") == "on"


def test_resolve_profile_ref_toggle_effort_has_no_unsupported_issue():
    import types as _types
    from pedacito import delegation_plan as dp
    cfg = _types.SimpleNamespace(profiles={
        "ds": {"model": "deepseek-r1",
               "base_url": "https://api.deepseek.com",
               "provider": "deepseek"},
    })
    resolution, issues = dp.resolve_profile_ref(cfg, "ds",
                                                thinking_effort="high")
    codes = {issue.code for issue in issues}
    assert "unsupported_thinking_effort" not in codes
    if resolution is not None:
        assert resolution.thinking_effort == "on"


def test_no_implicit_resume_call_sites_in_gui_startup_paths():
    # core.py (state init / reopen / payload) and jobs.py must never call
    # resume_pending_run outside its own definition and comments.
    for rel in ("pedacito/gui/core.py", "pedacito/gui/jobs.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        offenders = []
        for lineno, line in enumerate(source.splitlines(), 1):
            if "resume_pending_run(" not in line:
                continue
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("def "):
                continue
            offenders.append((lineno, stripped))
        assert not offenders, (rel, offenders)
    # the /api/state payload pins the explicit-resume gate
    core_source = (ROOT / "pedacito" / "gui" / "core.py").read_text(
        encoding="utf-8")
    assert '"resume_requires_explicit_action": True' in core_source


# ------------------------------------------------------ locale + LAN edges ----

@pytest.mark.parametrize("code", CODES)
def test_updated_help_strings_mention_new_subcommands(code):
    catalog = _catalog(code)
    usage = catalog["tui.security.usage"]
    for needle in ("/security scan", "/security lan", "/security diff",
                   "/security export", "/security remediate",
                   "/security review", "--confirm-scope"):
        assert needle in usage, (code, needle)
    assert "LAN" in catalog["cli.cmd.security.help"]
    assert catalog["tui.security.help"].strip()


@pytest.mark.parametrize("code", CODES)
def test_extra_consent_copy_keys_present_in_every_locale(code):
    catalog = _catalog(code)
    for key in ("tui.security.applied_none", "tui.security.remediation_note"):
        value = catalog[key]
        assert isinstance(value, str) and value.strip(), (code, key)


def test_scan_lan_localhost_target_maps_to_loopback():
    report = security_lan.scan_lan(
        ["localhost"], confirm_scope=False, ports=[8080],
        probe=lambda host, port: port == 8080,
        tls_probe=lambda host, port: None,
        banner_probe=lambda host, port: "",
        http_probe=lambda host, port, scheme: {
            "status": 0, "unauthenticated": False, "body_preview": ""})
    assert report["ok"] is True
    assert report["scope"] == ["localhost"]
    assert report["hosts"][0]["host"] == "127.0.0.1"


def test_prepare_hosted_review_preview_is_redacted():
    preview = security_lan.prepare_hosted_review_preview(_secret_report(),
                                                         extra_secrets=None)
    text = json.dumps(preview, ensure_ascii=False)
    for raw in _REDACT_FORBIDDEN:
        assert raw not in text
    assert preview.get("redaction", {}).get("applied") is True


def test_export_text_format_renders_plain_redacted_report():
    result = security_lan.export_report(_secret_report(), consent=True,
                                        format="text")
    assert result["ok"] is True
    assert result["format"] == "text"
    assert "Security Mode" in result["content"]
    for raw in ("prompt.ts.net", "router.lan", "abc123secret"):
        assert raw not in result["content"]


def test_redaction_does_not_mutate_the_passed_report():
    import copy
    report = _secret_report()
    snapshot = copy.deepcopy(report)
    security_lan.redact_report_for_export(report,
                                          extra_secrets=["needle-extra-42"])
    assert report == snapshot