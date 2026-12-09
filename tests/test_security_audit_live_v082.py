"""WP-8003 live mode: `pdc audit` (without --offline) is LLM-backed.

Pins the defect that live `pdc audit` silently ran the zero-model deterministic
runner. These tests inject a fake ``LLMClient`` and assert the DAG's
review/triage nodes really call the model, that secrets are redacted before the
prompt leaves, that `--max-cost`/`--max-minutes` stop further calls, and that
`--offline` stays fully deterministic with zero model calls.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pedacito import security_audit
from pedacito.config import Config


class FakeLLM:
    """A minimal LLMClient stand-in: records every prompt and returns the next
    reply from ``replies`` (cycling to the last)."""

    def __init__(self, model="fake-model", provider="fake", replies=("[]",),
                 cost_per_call=0.0):
        self.cfg = SimpleNamespace(model=model, provider=provider)
        self.stats = {"calls": 0, "cost": 0.0, "prompt_tokens": 0,
                      "completion_tokens": 0, "total_tokens": 0}
        self.replies = list(replies)
        self.cost_per_call = float(cost_per_call)
        self.prompts = []
        self.fail = False

    def provider_label(self):
        return str(self.cfg.provider)

    def chat(self, messages, max_tokens=None, **kwargs):
        self.stats["calls"] += 1
        self.stats["cost"] += self.cost_per_call
        self.stats["prompt_tokens"] += 12
        self.stats["completion_tokens"] += 6
        self.stats["total_tokens"] += 18
        self.prompts.append(messages)
        if self.fail:
            raise ConnectionError("unreachable model server")
        index = min(self.stats["calls"] - 1, len(self.replies) - 1)
        return self.replies[index]


def _prompt_text(fake):
    return "\n".join(
        str(item.get("content", ""))
        for messages in fake.prompts for item in messages)


def _finding(severity, category, file, line, title):
    return {"severity": severity, "category": category, "file": file,
            "line": line, "title": title, "evidence": "e",
            "recommendation": "r"}


def test_live_audit_invokes_llm_across_dag_nodes_and_reports_calls(tmp_path):
    (tmp_path / "app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
        encoding="utf-8")
    replies = [
        json.dumps([_finding("high", "path_traversal", "app.py", 10,
                             "traversal from recon")]),
        json.dumps([_finding("high", "unsafe_exec", "app.py", 20,
                             "eval from sast")]),
        json.dumps([_finding("medium", "secret_exposure", "config.py", 3,
                             "leak from secrets_deps")]),
        "[]",
    ]
    fake = FakeLLM(replies=replies)

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, client=fake)

    # Four nodes, one model call each (recon, sast, secrets_deps, triage).
    assert report.model_calls == 4
    assert fake.stats["calls"] == 4
    assert report.model == "fake-model"
    assert report.provider == "fake"

    agents = {finding.source_agent for finding in report.findings}
    assert "deterministic" in agents
    assert {"sec-recon", "sec-sast", "sec-secrets-deps"} <= agents
    # Deterministic shell=True finding and the DAG findings are all kept.
    assert any(f.category == "unsafe_exec" and f.source_agent == "deterministic"
               for f in report.findings)
    assert sum(1 for f in report.findings if f.category == "path_traversal") == 1
    assert sum(1 for f in report.findings if f.category == "secret_exposure") == 1
    assert report.workflow_name == "security-audit"
    assert report.warnings == ()


def test_live_audit_redacts_secrets_before_the_prompt(tmp_path):
    secret = "ghp_" + "a" * 36
    (tmp_path / "config.py").write_text(
        f'github_token = "{secret}"\n', encoding="utf-8")
    fake = FakeLLM()

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, client=fake)

    assert fake.prompts, "the live runner should have called the model"
    prompt_text = _prompt_text(fake)
    assert secret not in prompt_text
    # The returned report never carries the raw secret either.
    assert secret not in json.dumps(report.to_dict())


def test_live_audit_max_cost_stops_further_model_calls(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    fake = FakeLLM(cost_per_call=0.5)

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, client=fake, max_cost_usd=0.5)

    # recon ran (cost 0.5 >= max 0.5), the rest were skipped before calling.
    assert report.model_calls == 1
    assert fake.stats["calls"] == 1
    assert report.node_statuses.get("sast") == "skipped"
    assert report.node_statuses.get("secrets_deps") == "skipped"
    assert report.node_statuses.get("triage_sync") == "skipped"
    assert report.cost_usd == pytest.approx(0.5)


def test_live_audit_max_minutes_stops_further_model_calls(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    class FakeClock:
        def __init__(self):
            self.t = 0.0

        def monotonic(self):
            return self.t

    clock = FakeClock()
    monkeypatch.setattr(security_audit, "time", clock)

    fake = FakeLLM()

    def slow_chat(messages, max_tokens=None, **kwargs):
        clock.t += 120.0  # each model call consumes 2 minutes of wall clock
        return FakeLLM.chat(fake, messages, max_tokens=max_tokens, **kwargs)

    fake.chat = slow_chat

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, client=fake, max_minutes=1.0)

    # recon ran and blew the 1-minute deadline; no further node may call.
    assert report.model_calls == 1
    assert fake.stats["calls"] == 1
    assert report.node_statuses.get("sast") == "failed"


def test_offline_audit_makes_zero_model_calls(tmp_path):
    (tmp_path / "app.py").write_text(
        "subprocess.run('ls', shell=True)\n", encoding="utf-8")
    fake = FakeLLM()

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=True, client=fake)

    assert report.model_calls == 0
    assert fake.stats["calls"] == 0
    assert fake.prompts == []
    assert all(f.source_agent == "deterministic" for f in report.findings)


def test_live_audit_falls_back_to_deterministic_when_model_unreachable(tmp_path):
    (tmp_path / "app.py").write_text(
        "subprocess.run('ls', shell=True)\n", encoding="utf-8")
    fake = FakeLLM()
    fake.fail = True

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, client=fake)

    # Every node attempted a call and failed; the deterministic finding survives.
    assert report.model_calls == 4
    assert report.warnings
    assert any("unavailable" in warning for warning in report.warnings)
    assert any(f.category == "unsafe_exec" for f in report.findings)
    assert all(f.source_agent == "deterministic" for f in report.findings)
