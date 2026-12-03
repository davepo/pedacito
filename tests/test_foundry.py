from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import foundry


def _cfg(**kwargs):
    defaults = {
        "kv_cache_bytes_per_token": 0,
        "k_cache_quant": "",
        "v_cache_quant": "",
        "distill_max_cost_usd": 5.0,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_plan_training_is_offline_uses_argv_and_unknown_vram_does_not_fail(
        monkeypatch, tmp_path):
    from pedacito import profiler

    monkeypatch.setattr(profiler, "resolve_architecture",
                        lambda cfg, fetch=False: {})
    monkeypatch.setattr(profiler, "snapshot", lambda: {"vram": {"free_gb": 0}})
    plan = foundry.plan_training(
        _cfg(), backend="unsloth", base_model="Qwen-8B",
        dataset_dir=tmp_path, output_dir=tmp_path / "model",
        license_id="Apache-2.0")
    assert plan.vram_fits is True
    assert plan.available_vram_gb == 0
    assert plan.estimated_vram_gb > 0
    assert plan.qlora_r == 16 and plan.qlora_alpha == 32
    assert plan.argv[:3] == (foundry.sys.executable, "-m", "unsloth")
    assert plan.argv[-2:] == ("--max-seq-len", "8192")
    assert plan.license_ok


def test_plan_training_validates_backend_platform_and_license(monkeypatch,
                                                              tmp_path):
    monkeypatch.setattr(foundry.sys, "platform", "linux")
    with pytest.raises(ValueError, match="macOS"):
        foundry.plan_training(_cfg(), backend="mlx", base_model="m",
                              dataset_dir=tmp_path, output_dir=tmp_path / "o")
    with pytest.raises(ValueError, match="unsupported"):
        foundry.plan_training(_cfg(), backend="unknown", base_model="m",
                              dataset_dir=tmp_path, output_dir=tmp_path / "o")
    ok, note = foundry._license_status("CC-BY-NC-4.0")
    assert not ok and "restricted" in note
    ok, _ = foundry._license_status("unknown license")
    assert not ok
    ok, _ = foundry._license_status("")
    assert not ok
    ok, _ = foundry._license_status("proprietary-limited")
    assert not ok
    assert foundry._deterministic_verify_reply("```python\ndef ok():\n    return 1\n```")
    assert not foundry._deterministic_verify_reply("```python\ndef broken(:\n```")


def test_training_confirmation_refusal_and_dry_run_never_spawn(monkeypatch,
                                                               tmp_path):
    plan = foundry.TrainPlan(
        backend="unsloth", base_model="Qwen-8B",
        dataset_train=tmp_path / "train.jsonl",
        dataset_val=tmp_path / "val.jsonl",
        output_dir=tmp_path / "output", argv=("python", "-m", "unsloth"))

    def should_not_run(*args, **kwargs):
        raise AssertionError("no subprocess expected")

    monkeypatch.setattr(foundry.subprocess, "run", should_not_run)
    refused = foundry.run_training(plan)
    assert refused["refused"]
    dry = foundry.run_training(plan, dry_run=True)
    assert dry["ok"] and dry["dry_run"]
    assert dry["argv"] == ["python", "-m", "unsloth"]
    assert foundry.run_training(
        foundry.TrainPlan(**{**plan.__dict__, "license_ok": False}),
        confirm=True)["refused"]
    assert foundry.run_training(
        foundry.TrainPlan(**{**plan.__dict__, "vram_fits": False}),
        confirm=True)["refused"]


def test_training_uses_shell_false_safe_env_and_timeout(monkeypatch, tmp_path):
    plan = foundry.TrainPlan(
        backend="unsloth", base_model="Qwen-8B",
        dataset_train=tmp_path / "train.jsonl",
        dataset_val=tmp_path / "val.jsonl",
        output_dir=tmp_path / "output", argv=("python", "-m", "unsloth"))
    seen = {}

    class Completed:
        returncode = 0
        stdout = "done"
        stderr = ""

    monkeypatch.setattr(foundry.safety, "child_env", lambda: {"PATH": "safe"})

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return Completed()

    monkeypatch.setattr(foundry.subprocess, "run", fake_run)
    result = foundry.run_training(plan, confirm=True, timeout_s=33)
    assert result["ok"]
    assert seen["shell"] is False
    assert seen["timeout"] == 33
    assert seen["env"] == {"PATH": "safe"}
    assert seen["argv"] == list(plan.argv)


def test_promotion_requires_pass_at_1_gain_and_exports_card_pack(monkeypatch):
    from pedacito import model_packs, modelcard

    saved = []
    monkeypatch.setattr(modelcard, "save_card",
                        lambda card: saved.append(card) or Path("card.json"))
    monkeypatch.setattr(model_packs, "export_model_pack",
                        lambda cfg, name, profiles, out_path: Path(out_path))
    scores = {"base": 0.70, "candidate": 0.74}
    rejected = foundry.evaluate_and_promote(
        _cfg(), base_profile="base", candidate_profile="candidate",
        min_gain=0.05, evaluator=lambda profile: scores[profile])
    assert not rejected.promoted
    assert rejected.card_path == ""
    promoted = foundry.evaluate_and_promote(
        _cfg(), base_profile="base", candidate_profile="candidate",
        min_gain=0.02, export_pack_name="candidate",
        holdout_ids=("holdout-a",),
        evaluator=lambda profile: scores[profile])
    assert promoted.promoted
    assert promoted.delta == pytest.approx(0.04)
    assert promoted.card_path == "card.json"
    assert promoted.pack_path.endswith("candidate.json")
    assert saved[0]["measured"]["pass_at_1"] == pytest.approx(0.74)
    assert saved[0]["measured"]["holdout_ids"] == ["holdout-a"]


def test_distillation_only_persists_verified_redacted_records(tmp_path):
    def runner(task, **kwargs):
        if task == "bad":
            return {"verify_passed": False, "cost_usd": 0.1,
                    "messages": [{"role": "assistant", "content": "no"}]}
        return {
            "verify_passed": True, "cost_usd": 0.1,
            "messages": [
                {"role": "user", "content": "use sk-abcdefghijklmnopqrstuvwxyz123456"},
                {"role": "assistant", "content": "A verified response"},
            ],
        }

    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher",
        tasks=["bad", "good"], runner=runner)
    assert report.tasks_total == 2
    assert report.tasks_attempted == 2
    assert report.tasks_verified == 1
    assert len(report.trajectory_paths) == 1
    saved = json.loads(Path(report.trajectory_paths[0]).read_text(
        encoding="utf-8"))
    assert saved["metadata"]["verify_passed"] is True
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in json.dumps(saved)


def test_distillation_budget_stops_and_dry_run_is_inert(monkeypatch, tmp_path):
    calls = []

    def runner(task, **kwargs):
        calls.append(task)
        return {"verify_passed": True, "cost_usd": 1.0,
                "messages": [{"role": "user", "content": task},
                             {"role": "assistant", "content": "ok"}]}

    dry = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher", tasks=["a", "b"],
        max_cost_usd=1.0, dry_run=True, runner=runner)
    assert dry.tasks_total == 2
    assert dry.tasks_attempted == 0
    assert calls == []
    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher",
        tasks=["a", "b", "c"], max_cost_usd=1.0, runner=runner)
    assert report.tasks_attempted == 1
    assert report.tasks_verified == 1
    assert report.stopped_by_budget
    assert calls == ["a"]


def test_distillation_residual_secret_drops_record(tmp_path, monkeypatch):
    monkeypatch.setattr(foundry.safety, "redact", lambda text: text)

    class Finding:
        secret = "BADSECRET"
        raw_match = "BADSECRET"

    monkeypatch.setattr(
        foundry.security, "scan_text_for_secrets",
        lambda text: [Finding()] if "BADSECRET" in text
        or "[REDACTED]" in text else [])
    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher", tasks=["task"],
        runner=lambda task: {
            "verify_passed": True, "cost_usd": 0.1,
            "messages": [{"role": "user", "content": "BADSECRET"},
                         {"role": "assistant", "content": "ok"}]})
    assert report.tasks_verified == 0
    assert report.trajectory_paths == ()
    assert not (tmp_path / ".pedacito" / "trajectories").exists()


def test_distillation_redacts_unquoted_and_prose_secrets(tmp_path):
    """BUG-01: `distill` redacts `password=...` and prose password statements."""
    def runner(task, **kwargs):
        return {
            "verify_passed": True, "cost_usd": 0.1,
            "messages": [
                {"role": "user",
                 "content": "Confirm the password is mySuperSecretValue99."},
                {"role": "assistant",
                 "content": "password=mySuperSecretValue99 ok"},
            ],
        }

    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher", tasks=["task"],
        runner=runner)
    assert report.tasks_verified == 1
    assert len(report.trajectory_paths) == 1
    saved = json.loads(Path(report.trajectory_paths[0]).read_text(
        encoding="utf-8"))
    assert "mySuperSecretValue99" not in json.dumps(saved)
    assert "[REDACTED]" in json.dumps(saved)


def test_distillation_custom_runner_over_cap_first_task_stops(tmp_path):
    """BUG-03: a custom runner that overruns the cap on the first task must
    report `stopped_by_budget=True` (it used to print ... 0 False)."""
    def runner(task, **kwargs):
        return {"cost_usd": 0.05}

    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher", tasks=["a"],
        max_cost_usd=0.01, runner=runner)
    assert report.cost_usd == 0.05
    assert report.tasks_verified == 0
    assert report.stopped_by_budget is True


def test_distillation_preflight_refuses_before_a_billable_call(monkeypatch,
                                                               tmp_path):
    """BUG-03: the default runner refuses pre-call ($0.00 spent) when even the
    cheapest call cannot fit the remaining budget."""
    teacher = SimpleNamespace(price_input_per_mtok=0.5,
                              price_output_per_mtok=2.0,
                              max_tokens_answer=2048)
    monkeypatch.setattr(foundry, "_load_teacher_cfg", lambda profile: teacher)
    calls = []

    def default_runner(task, *, teacher_profile, cfg, max_tokens=None):
        calls.append(max_tokens)
        return {"verify_passed": True, "cost_usd": 0.0,
                "messages": [{"role": "user", "content": task},
                             {"role": "assistant", "content": "ok"}]}

    monkeypatch.setattr(foundry, "_default_distill_runner", default_runner)
    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher",
        tasks=["a" * 400], max_cost_usd=0.0001)
    assert report.stopped_by_budget is True
    assert report.cost_usd == 0.0
    assert report.tasks_attempted == 0
    assert calls == []


def test_distillation_preflight_clamps_max_tokens(monkeypatch, tmp_path):
    """BUG-03: the default runner clamps `max_tokens` so the worst-case call
    fits the remaining budget."""
    teacher = SimpleNamespace(price_input_per_mtok=0.5,
                              price_output_per_mtok=2.0,
                              max_tokens_answer=2048)
    monkeypatch.setattr(foundry, "_load_teacher_cfg", lambda profile: teacher)
    seen = {}

    def default_runner(task, *, teacher_profile, cfg, max_tokens=None):
        seen["max_tokens"] = max_tokens
        return {"verify_passed": True, "cost_usd": 0.0,
                "messages": [{"role": "user", "content": task},
                             {"role": "assistant", "content": "ok"}]}

    monkeypatch.setattr(foundry, "_default_distill_runner", default_runner)
    report = foundry.run_distillation(
        tmp_path, _cfg(), teacher_profile="teacher",
        tasks=["a" * 400], max_cost_usd=0.004)
    assert not report.stopped_by_budget
    assert report.tasks_verified == 1
    assert seen["max_tokens"] == 1973


def test_pass_rate_accepts_common_evaluator_shapes():
    assert foundry._pass_rate({"passed": 3, "total": 4}) == 0.75
    assert foundry._pass_rate((7, 10)) == 0.7
    assert foundry._pass_rate({"pass@1": 0.8}) == 0.8
    with pytest.raises(ValueError):
        foundry._pass_rate("not a score")


def test_deterministic_verify_checks_unlabeled_python_fences():
    """BUG-02: an untagged fence containing broken Python must not verify."""
    assert foundry._deterministic_verify_reply(
        "```\ndef ok():\n    return 1\n```")
    assert not foundry._deterministic_verify_reply(
        "```\ndef broken(: pass\n```")
    assert not foundry._deterministic_verify_reply(
        "```py\nclass broken(:\n    pass\n```")
    # Explicitly tagged non-Python fences are left untouched.
    assert foundry._deterministic_verify_reply(
        "```sh\nif [ -f x ]; then echo yes; fi\n```")
    assert foundry._deterministic_verify_reply(
        "```html\n<!doctype html>\n```")
    assert foundry._deterministic_verify_reply(
        "```text\nNot python: def broken(:\n```")


def test_training_dry_run_returns_plan_and_warnings_even_when_gates_fail(
        tmp_path):
    """BUG-04: dry run reports the plan instead of aborting on VRAM/license."""
    train = tmp_path / "train.jsonl"
    plan = foundry.TrainPlan(
        backend="unsloth", base_model="Qwen-8B",
        dataset_train=train, dataset_val=tmp_path / "val.jsonl",
        output_dir=tmp_path / "out", estimated_vram_gb=8.0,
        available_vram_gb=4.0, vram_fits=False, license_ok=False,
        license_note="license gate failed",
        argv=("python", "-m", "unsloth"))
    result = foundry.run_training(plan, dry_run=True)
    assert result["ok"] and result["dry_run"]
    assert result["argv"] == ["python", "-m", "unsloth"]
    assert result["vram_fits"] is False
    assert result["license_ok"] is False
    joined = " ".join(result["warnings"])
    assert "VRAM" in joined and "license gate failed" in joined
    assert "missing" in joined
    assert foundry.run_training(plan, confirm=True)["refused"]

    train.write_text("", encoding="utf-8")
    empty = foundry.run_training(plan, dry_run=True)
    assert any("empty" in warning for warning in empty["warnings"])


def test_cmd_train_dry_run_prints_argv_vram_and_warnings(monkeypatch, capsys,
                                                          tmp_path):
    """BUG-04: text dry run agrees with the JSON plan and shows warnings."""
    from pedacito.cli import cmd_models

    plan = foundry.TrainPlan(
        backend="unsloth", base_model="Qwen-8B",
        dataset_train=tmp_path / "train.jsonl",
        dataset_val=tmp_path / "val.jsonl",
        output_dir=tmp_path / "out", estimated_vram_gb=8.0,
        available_vram_gb=4.0, vram_fits=False,
        argv=("python", "-m", "unsloth"))
    monkeypatch.setattr(cmd_models, "_light_config",
                        lambda args: _cfg(train_backend="unsloth"))
    monkeypatch.setattr(foundry, "plan_training", lambda *a, **k: plan)
    monkeypatch.setattr(foundry, "run_training", lambda *a, **k: {
        "ok": True, "dry_run": True, "argv": list(plan.argv),
        "estimated_vram_gb": 8.0, "available_vram_gb": 4.0,
        "vram_fits": False, "license_ok": True, "license_note": "",
        "warnings": ["estimated VRAM 8.00 GB exceeds available 4.00 GB",
                     "training dataset is empty (0 bytes): train.jsonl"]})
    args = SimpleNamespace(
        backend="unsloth", base_model="Qwen-8B",
        dataset_dir=str(tmp_path), output=str(tmp_path / "out"),
        qlora_r=16, max_seq_len=8192, license_id="Apache-2.0",
        yes=False, dry_run=True, timeout=14400, json=False,
        config=None, profile=None, root=str(tmp_path))

    assert cmd_models._cmd_train(args) == 0
    out = capsys.readouterr().out
    assert "argv: python -m unsloth" in out
    assert "estimated VRAM: 8.00 GB" in out
    assert "available: 4.00 GB" in out
    assert "warning: estimated VRAM" in out
    assert "warning: training dataset is empty" in out


def test_cmd_distill_dry_run_prints_plan_with_tiny_cost_precision(
        monkeypatch, capsys, tmp_path):
    """BUG-05/BUG-16: a dry run names the tasks, teacher and exact cap."""
    from pedacito.cli import cmd_models

    report = foundry.DistillReport(
        teacher_profile="teacher", tasks_total=3, tasks_attempted=0,
        tasks_verified=0, cost_usd=0.0, budget_cap_usd=0.00001,
        stopped_by_budget=False, trajectory_paths=())
    monkeypatch.setattr(cmd_models, "_light_config", lambda args: _cfg())
    monkeypatch.setattr(foundry, "run_distillation",
                        lambda *a, **k: report)
    args = SimpleNamespace(
        teacher_profile="teacher", task=["a", "b", "c"],
        max_cost=0.00001, dry_run=True, json=False,
        config=None, profile=None, root=str(tmp_path))

    assert cmd_models._cmd_distill(args) == 0
    out = capsys.readouterr().out
    assert "Dry run: would distill 3 task(s)" in out
    assert "teacher 'teacher'" in out
    assert "$0.00001" in out
    assert "Distilled 0/0" not in out


def test_cmd_distill_cost_cap_overrun_with_no_verified_task_exits_2(
        monkeypatch, capsys, tmp_path):
    """BUG-05: an over-cap run that verified nothing must fail loudly."""
    from pedacito.cli import cmd_models

    report = foundry.DistillReport(
        teacher_profile="teacher", tasks_total=2, tasks_attempted=2,
        tasks_verified=0, cost_usd=0.5, budget_cap_usd=0.1,
        stopped_by_budget=True, trajectory_paths=())
    monkeypatch.setattr(cmd_models, "_light_config", lambda args: _cfg())
    monkeypatch.setattr(foundry, "run_distillation",
                        lambda *a, **k: report)
    args = SimpleNamespace(
        teacher_profile="teacher", task=["a", "b"], max_cost=0.1,
        dry_run=False, json=False, config=None, profile=None,
        root=str(tmp_path))

    assert cmd_models._cmd_distill(args) == 2
    captured = capsys.readouterr()
    assert "Distilled 0/2" in captured.out
    assert "cost cap overrun" in captured.err.lower()
    assert "$0.50" in captured.err and "$0.10" in captured.err
