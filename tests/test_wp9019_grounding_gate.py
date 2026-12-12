"""WP-9019: the source-grounded material-hallucination gate.

Deterministic and offline: tmp-path fixture projects, in-memory Indexes,
scripted judges and scripted eval models. Covers Stage-1 path/line/symbol/
test/metric/severity/conclusion verification, Material-vs-Minor classification,
the opt-in fail-safe Stage-2 judge, and the additive integrations into the
security audit, review summaries, campaign handoffs, eval question rows and
the CLI ask/explain surfaces.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import grounding_gate, review, security_audit  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.grounding_gate import (  # noqa: E402
    GroundingFinding,
    GroundingReport,
    blocks_auto_accept,
    verify_deliverable,
)

APP_SRC = (
    "import os\n"
    "\n"
    "TAX_RATE = 0.08\n"
    "\n"
    "def add_tax(amount):\n"
    "    return amount * (1 + TAX_RATE)\n"
    "\n"
    "class Cart:\n"
    "    def total(self):\n"
    "        return add_tax(10)\n"
)  # 10 lines


@pytest.fixture()
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(APP_SRC, encoding="utf-8")
    (root / "src" / "empty.py").write_text("", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    return root


def _index(root):
    from pedacito.chunker import chunk_source
    from pedacito.index import Index
    chunks = []
    for rel in ("src/app.py", "README.md"):
        chunks.extend(chunk_source(rel, (root / rel).read_text(encoding="utf-8")))
    return Index(root, chunks)


# --------------------------------------------------------------------------- #
# Stage 1: paths, lines, symbols                                              #
# --------------------------------------------------------------------------- #

def test_grounded_deliverable_is_ok_and_silent(proj):
    text = ("Tax is added by `add_tax` in src/app.py:5-6. "
            "The `Cart.total` method calls it.")
    report = verify_deliverable(text, root=proj, index=_index(proj))
    assert isinstance(report, GroundingReport)
    assert report.ok and report.material_count == 0 and report.minor_count == 0
    assert report.findings == ()
    assert report.format_banner() == ""
    assert not blocks_auto_accept(report)
    assert report.checked_paths >= 1
    assert report.checked_symbols >= 2
    assert report.checked_lines >= 1
    assert not report.stage2_used
    assert "grounded" in report.summary


def test_fabricated_file_is_material(proj):
    report = verify_deliverable("See src/ghost.py for the fix.",
                                root=proj, index=_index(proj))
    assert not report.ok and report.material_count == 1
    finding = report.findings[0]
    assert isinstance(finding, GroundingFinding)
    assert finding.severity == "material"
    assert finding.kind == "fabricated_file"
    assert finding.path == "src/ghost.py"
    assert blocks_auto_accept(report)
    banner = report.format_banner()
    assert "auto-accept blocked" in banner and "fabricated_file" in banner


def test_bare_basename_matches_index_and_disk(proj):
    # "app.py" lives at src/app.py: a bare basename citation is grounded,
    # both with an Index and via the bounded disk walk without one.
    assert verify_deliverable("It is in app.py.", root=proj,
                              index=_index(proj)).material_count == 0
    assert verify_deliverable("It is in app.py.", root=proj).material_count == 0


def test_urls_versions_placeholders_modules_are_not_paths(proj):
    text = ("Download from https://example.com/src/ghost.py or "
            "http://x.io/a/b.py. Needs python3.11 and v1.2.3. Copy "
            "path/to/file.py as a template. Use `os.path` and see "
            "www.example.com/foo/bar.py. Edit your/project/main.py or "
            "<file>. The ratio is 3:1.")
    report = verify_deliverable(text, root=proj, index=_index(proj))
    assert report.findings == ()
    assert report.checked_paths == 0


def test_line_out_of_range_minor_vs_material(proj):
    idx = _index(proj)
    small = verify_deliverable("See src/app.py:12.", root=proj, index=idx)
    assert small.minor_count == 1 and small.material_count == 0
    assert small.findings[0].kind == "line_out_of_range"
    assert small.findings[0].severity == "minor"
    assert small.findings[0].line == 12
    assert small.ok and not blocks_auto_accept(small)

    gross = verify_deliverable("See src/app.py:900.", root=proj, index=idx)
    assert gross.material_count == 1
    assert gross.findings[0].severity == "material"

    empty = verify_deliverable("See src/empty.py:1.", root=proj, index=idx)
    assert empty.material_count == 1
    assert "empty" in empty.findings[0].evidence

    real = verify_deliverable('File "src/app.py", line 6.', root=proj, index=idx)
    assert real.findings == ()
    github = verify_deliverable("src/app.py#L5-L6", root=proj, index=idx)
    assert github.findings == ()


def test_symbol_claims_tied_to_real_files(proj):
    idx = _index(proj)
    backticked = verify_deliverable(
        "The `ghost_func()` helper in src/app.py does it.", root=proj, index=idx)
    assert backticked.material_count == 1
    assert backticked.findings[0].kind == "fabricated_symbol"

    bare_call = verify_deliverable(
        "ghost_func() in src/app.py does it.", root=proj, index=idx)
    assert bare_call.material_count == 1

    node_id = verify_deliverable(
        "Run src/app.py::Cart::ghost_method.", root=proj, index=idx)
    assert any(f.kind == "fabricated_symbol" for f in node_id.findings)

    real_node = verify_deliverable(
        "src/app.py::Cart::total works.", root=proj, index=idx)
    assert real_node.material_count == 0

    # a dotted module reference is not a claim about the cited file
    module_ref = verify_deliverable(
        "`pedacito.grounding_gate` guards src/app.py.", root=proj, index=idx)
    assert module_ref.material_count == 0

    # symbols on a line without a real file citation are not checked
    loose = verify_deliverable("`ghost_func()` does it.", root=proj, index=idx)
    assert loose.findings == ()


def test_sensitive_traversal_and_absolute_paths_are_skipped(proj):
    text = ("../outside.py /etc/passwd C:/windows/evil.py .env "
            ".git/config .pedacito/state.json")
    report = verify_deliverable(text, root=proj, index=_index(proj))
    assert report.findings == ()


def test_no_root_and_no_index_flags_nothing():
    report = verify_deliverable("See src/ghost.py and app.py:999.")
    assert report.ok and report.findings == ()


def test_report_to_dict_shape(proj):
    report = verify_deliverable("See src/ghost.py.", root=proj)
    data = report.to_dict()
    assert set(data) == {
        "ok", "material_count", "minor_count", "findings", "checked_paths",
        "checked_symbols", "checked_lines", "stage2_used", "summary"}
    assert data["ok"] is False
    assert data["findings"][0]["severity"] == "material"
    assert data["findings"][0]["kind"] == "fabricated_file"
    assert json.loads(json.dumps(data)) == data


# --------------------------------------------------------------------------- #
# Stage 1: evidence-backed claims                                             #
# --------------------------------------------------------------------------- #

def test_false_test_pass_claims(proj):
    text = "All tests pass after the change."
    red = verify_deliverable(text, root=proj, evidence={"exit_code": 1})
    assert red.material_count == 1
    assert red.findings[0].kind == "false_test_pass"
    assert verify_deliverable(text, root=proj,
                              evidence={"exit_code": 0}).material_count == 0
    # no evidence at all: never flag (Stage 2's job)
    assert verify_deliverable(text, root=proj).material_count == 0
    out_red = verify_deliverable(
        text, root=proj, evidence={"tool_outputs": ["1 failed, 2 passed"]})
    assert out_red.material_count == 1
    dict_red = verify_deliverable(
        text, root=proj,
        evidence={"test_result": {"passed": False, "output": "FAILED tests/x.py"}})
    assert dict_red.material_count == 1
    green_output = verify_deliverable(
        text, root=proj, evidence={"test_output": "3 passed in 0.1s"})
    assert green_output.material_count == 0


def test_metric_mismatch(proj):
    evidence = {"metrics": {"coverage": 82.0}}
    bad = verify_deliverable("Coverage is 40% after the change.",
                             root=proj, evidence=evidence)
    assert bad.material_count == 1
    assert bad.findings[0].kind == "metric_mismatch"
    assert verify_deliverable("Coverage is 82% after the change.",
                              root=proj, evidence=evidence).material_count == 0
    assert verify_deliverable("coverage: 0.82", root=proj,
                              evidence=evidence).material_count == 0
    # named without a number is not a numeric claim
    assert verify_deliverable("Coverage matters.", root=proj,
                              evidence=evidence).material_count == 0


def test_wrong_severity(proj):
    evidence = {"severities": {"src/app.py": "low"}}
    bad = verify_deliverable("src/app.py has a critical flaw.",
                             root=proj, evidence=evidence)
    assert bad.material_count == 1
    assert bad.findings[0].kind == "wrong_severity"
    assert verify_deliverable("src/app.py has a low flaw.",
                              root=proj, evidence=evidence).material_count == 0
    negated = verify_deliverable("src/app.py is not critical.",
                                 root=proj, evidence=evidence)
    assert negated.material_count == 0


def test_inverted_conclusion(proj):
    evidence = {"findings": [{"severity": "high", "file": "src/app.py"}]}
    bad = verify_deliverable("The audit found no vulnerabilities.",
                             root=proj, evidence=evidence)
    assert bad.material_count == 1
    assert bad.findings[0].kind == "inverted_conclusion"
    bad2 = verify_deliverable("The audit found 3 vulnerabilities.",
                              root=proj, evidence={"findings": []})
    assert bad2.material_count == 1
    assert verify_deliverable("The audit found 1 vulnerability.",
                              root=proj, evidence=evidence).material_count == 0


# --------------------------------------------------------------------------- #
# Stage 2: opt-in, strict JSON, fail-safe                                     #
# --------------------------------------------------------------------------- #

def _judge_reply():
    return json.dumps({"findings": [{
        "severity": "material", "kind": "inverted_conclusion",
        "claim": "claims X but the evidence says Y", "evidence": "judge",
        "path": "", "line": None}]})


def test_stage2_adds_findings_only_when_opted_in(proj):
    calls = []

    def judge(prompt):
        calls.append(prompt)
        return _judge_reply()

    report = verify_deliverable("Some prose.", root=proj,
                                stage2=True, judge_fn=judge)
    assert report.stage2_used and report.material_count == 1
    assert len(calls) == 1 and "STRICT JSON" in calls[0]

    # without stage2=True the judge is never called
    calls.clear()
    report2 = verify_deliverable("Some prose.", root=proj, judge_fn=judge)
    assert not report2.stage2_used and calls == [] and report2.ok

    # stage2=True without a judge is a no-op, not a crash
    report3 = verify_deliverable("Some prose.", root=proj, stage2=True)
    assert not report3.stage2_used and report3.ok


def test_stage2_fails_safe_on_error_timeout_and_bad_json(proj):
    def boom(prompt):
        raise RuntimeError("model down")

    report = verify_deliverable("See src/ghost.py.", root=proj,
                                stage2=True, judge_fn=boom)
    assert not report.stage2_used
    assert report.material_count == 1          # Stage 1 intact

    bad_json = verify_deliverable("Some prose.", root=proj, stage2=True,
                                  judge_fn=lambda p: "not json at all")
    assert not bad_json.stage2_used and bad_json.ok

    wrong_shape = verify_deliverable("Some prose.", root=proj, stage2=True,
                                     judge_fn=lambda p: '{"nope": 1}')
    assert not wrong_shape.stage2_used and wrong_shape.ok

    # a hanging judge hits the timeout and fails safe
    import threading
    release = threading.Event()

    def hang(prompt):
        release.wait(30)
        return _judge_reply()

    original = grounding_gate._JUDGE_TIMEOUT_S
    grounding_gate._JUDGE_TIMEOUT_S = 0.2
    try:
        hung = verify_deliverable("Some prose.", root=proj,
                                  stage2=True, judge_fn=hang)
    finally:
        grounding_gate._JUDGE_TIMEOUT_S = original
        release.set()
    assert not hung.stage2_used and hung.ok


def test_stage2_client_like_judge_fences_and_dedupe(proj):
    class Client:
        def chat_json(self, messages, schema, max_tokens):
            return {"findings": [{"severity": "minor",
                                  "kind": "unverified_claim",
                                  "claim": "unclear provenance"}]}

    report = verify_deliverable("Some prose.", root=proj,
                                stage2=True, judge_fn=Client())
    assert report.stage2_used and report.minor_count == 1
    assert report.ok and not blocks_auto_accept(report)

    fenced = verify_deliverable(
        "Some prose.", root=proj, stage2=True,
        judge_fn=lambda p: "```json\n" + _judge_reply() + "\n```")
    assert fenced.stage2_used and fenced.material_count == 1

    # the judge repeating a Stage-1 finding does not double-count it
    def dup(prompt):
        return json.dumps({"findings": [{
            "severity": "material", "kind": "fabricated_file",
            "claim": "src/ghost.py", "path": "src/ghost.py"}]})

    deduped = verify_deliverable("See src/ghost.py.", root=proj,
                                 stage2=True, judge_fn=dup)
    assert deduped.stage2_used and deduped.material_count == 1


# --------------------------------------------------------------------------- #
# integration: security audit                                                 #
# --------------------------------------------------------------------------- #

def test_audit_report_carries_grounding_and_markdown(tmp_path):
    (tmp_path / "app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
        encoding="utf-8")
    report = security_audit.run_security_audit(tmp_path, Config(), offline=True)
    assert report.findings
    assert report.grounding.get("ok") is True
    assert report.grounding.get("material_count") == 0
    assert "grounding" in report.to_dict()
    assert not security_audit.auto_accept_blocked(report)
    markdown = security_audit.render_markdown(report)
    assert "## Findings" in markdown and "SEC-001" in markdown
    assert "Grounding Check" not in markdown      # clean report: no section


def test_audit_dag_fabricated_file_is_flagged(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    def runner(node, ctx):
        if node.kind == "blackboard_sync":
            return {"status": "done", "summary": "triage"}
        return {"status": "done", "summary": "x", "findings": [
            {"severity": "high", "category": "injection", "file": "ghost.py",
             "line": 1, "title": "t", "evidence": "", "recommendation": ""}]}

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, runner=runner)
    assert report.grounding.get("material_count", 0) >= 1
    assert security_audit.auto_accept_blocked(report)
    markdown = security_audit.render_markdown(report)
    assert "## Grounding Check" in markdown
    assert "auto-accept blocked" in markdown


def test_audit_material_grounding_blocks_unattended_auto_accept(tmp_path):
    (tmp_path / "app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
        encoding="utf-8")
    report = security_audit.run_security_audit(tmp_path, Config(), offline=True)
    assert report.findings
    flagged = replace(report, grounding={
        "ok": False, "material_count": 1, "minor_count": 0,
        "findings": [{"severity": "material", "kind": "fabricated_file",
                      "claim": "ghost.py", "evidence": "", "path": "ghost.py",
                      "line": None}],
        "checked_paths": 1, "checked_symbols": 0, "checked_lines": 0,
        "stage2_used": False, "summary": "1 material"})
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.approval_policy = "never"
    result = security_audit.remediate_findings(
        tmp_path, cfg, flagged, [report.findings[0].finding_id])
    assert result.error and "grounding" in result.error
    assert result.worktree_path == "" and not result.verified_green
    # attended runs are not blocked by the gate (a human decides)
    assert not security_audit.auto_accept_blocked(report)


# --------------------------------------------------------------------------- #
# integration: review summaries                                               #
# --------------------------------------------------------------------------- #

def test_review_summary_verification(proj):
    good = review.verify_review_summary("Changed src/app.py:5.", proj)
    assert good.ok and good.format_banner() == ""
    bad = review.verify_review_summary("Changed src/ghost.py.", proj)
    assert not bad.ok and blocks_auto_accept(bad)
    assert review.verify_review_summary("", proj).ok


# --------------------------------------------------------------------------- #
# integration: campaign handoffs                                              #
# --------------------------------------------------------------------------- #

def _campaign(tmp_path, summary, facts=None):
    from pedacito.campaign import (CampaignRunner, WorkPackage, approve_plan,
                                   plan_campaign)
    root = tmp_path / "camp"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        if facts:
            wp.micro_facts.update(facts)
        return {"ok": True, "summary": summary}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    return plan, runner.run()


def test_campaign_handoff_grounding_metadata_and_section(tmp_path):
    plan, result = _campaign(
        tmp_path, "Bumped VALUE in mod.py. See ghost.py for details.")
    assert result["ok"] is True and result["applied"] == ["A"]
    assert "grounding" in result and "A" in result["grounding"]
    assert result["grounding"]["A"]["material_count"] >= 1
    brief = plan.work_packages[0].handoff_brief
    assert "## Grounding Check" in brief
    assert "ghost.py" in brief
    assert "auto-acceptance" in brief


def test_campaign_clean_brief_is_unchanged(tmp_path):
    plan, result = _campaign(tmp_path, "bumped")
    assert result["ok"] is True
    assert result["grounding"]["A"]["material_count"] == 0
    assert plan.work_packages[0].handoff_brief == "bumped"


def test_campaign_false_test_pass_in_handoff(tmp_path):
    plan, result = _campaign(
        tmp_path, "all tests pass", {"_test_output": "1 failed, 2 passed"})
    assert result["grounding"]["A"]["material_count"] >= 1
    kinds = {f["kind"] for f in result["grounding"]["A"]["findings"]}
    assert "false_test_pass" in kinds
    assert "## Grounding Check" in plan.work_packages[0].handoff_brief


# --------------------------------------------------------------------------- #
# integration: eval question rows                                             #
# --------------------------------------------------------------------------- #

def test_eval_question_rows_carry_grounding_flags(tmp_path):
    from pedacito import evalrun
    from test_features_misc import EvalModel, _eval_cfg
    task = next(t for t in evalrun.TASKS if t.id == "py-where-is-tax")
    read = [{"action": "read", "file": "shop/pricing.py", "start": 1,
             "end": 30}]
    clean = evalrun.run_task(
        task, EvalModel("add_tax in shop/pricing.py adds it.", read),
        _eval_cfg(), tmp_path)
    assert clean["passed"]
    assert clean["material_hallucinations"] == 0
    assert clean["minor_hallucinations"] == 0
    assert clean["hallucination_findings"] == []

    # a passing answer that ALSO cites a fabricated file: the classic verdict
    # stays green, but the hallucination-gated all-pass rate drops.
    halluc = evalrun.run_task(
        task, EvalModel("add_tax in shop/pricing.py adds it. "
                        "See also shop/taxes.py.", read),
        _eval_cfg(), tmp_path)
    assert halluc["passed"]
    assert halluc["material_hallucinations"] == 1
    assert halluc["hallucination_findings"][0]["kind"] == "fabricated_file"
    summary = evalrun.summarise([clean, halluc])
    assert summary["all_pass_rate"] == 1.0
    assert summary["hallucination_gated_all_pass_rate"] == 0.5


def test_eval_bare_basename_reply_is_not_a_false_positive(tmp_path):
    from pedacito import evalrun
    from test_features_misc import EvalModel, _eval_cfg
    task = next(t for t in evalrun.TASKS if t.id == "py-where-is-tax")
    row = evalrun.run_task(task, EvalModel("It is in cart.py."), _eval_cfg(),
                           tmp_path)
    assert row["failure"] == "retrieval miss"      # classic verdict unchanged
    assert row["material_hallucinations"] == 0     # shop/cart.py exists


# --------------------------------------------------------------------------- #
# integration: CLI ask/explain                                                #
# --------------------------------------------------------------------------- #

def test_grounding_warning_helper(proj):
    from pedacito.cli import cmd_run
    idx = _index(proj)
    assert cmd_run._grounding_warning_for_answer(
        "See src/app.py.", proj, idx) == ""
    banner = cmd_run._grounding_warning_for_answer(
        "See src/ghost.py.", proj, idx)
    assert "fabricated_file" in banner and "auto-accept blocked" in banner
    # never raises, even on nonsense inputs
    assert cmd_run._grounding_warning_for_answer(None, None, None) == ""


def test_cmd_explain_prints_banner_on_stderr_only(proj, monkeypatch, capsys):
    from pedacito import explain
    from pedacito.cli import cmd_run
    idx = _index(proj)
    monkeypatch.setattr(
        explain, "answer",
        lambda agent, q, images=None: "See src/ghost.py.")
    agent = SimpleNamespace(index=idx)
    client = SimpleNamespace(stats={"calls": 0, "completion_tokens": 0,
                                    "seconds": 0.0})
    args = SimpleNamespace(question_opt="what?")
    assert cmd_run._cmd_explain(args, client, agent) == 0
    cap = capsys.readouterr()
    assert "See src/ghost.py." in cap.out
    assert "fabricated_file" in cap.err

    # a grounded answer: stdout identical, no banner on stderr
    monkeypatch.setattr(
        explain, "answer",
        lambda agent, q, images=None: "See src/app.py.")
    assert cmd_run._cmd_explain(args, client, agent) == 0
    cap = capsys.readouterr()
    assert "See src/app.py." in cap.out
    assert "GROUNDING" not in cap.err.upper()
    assert "fabricated" not in cap.err


def test_ask_verify_outcome_grounds_prose_answers(proj, capsys):
    from pedacito import cli
    idx = _index(proj)
    tr = SimpleNamespace(reply="See src/ghost.py.", idx=idx, tests_ok=None)
    passed, ran = cli._ask_verify_outcome(proj, Config(), "", tr, applied=False)
    assert passed is None and ran is False
    assert "fabricated_file" in capsys.readouterr().err

    grounded = SimpleNamespace(reply="See src/app.py.", idx=idx, tests_ok=None)
    passed, ran = cli._ask_verify_outcome(proj, Config(), "", grounded,
                                          applied=False)
    assert passed is None and ran is False
    assert capsys.readouterr().err == ""
