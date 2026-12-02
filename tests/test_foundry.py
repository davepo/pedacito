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


def test_pass_rate_accepts_common_evaluator_shapes():
    assert foundry._pass_rate({"passed": 3, "total": 4}) == 0.75
    assert foundry._pass_rate((7, 10)) == 0.7
    assert foundry._pass_rate({"pass@1": 0.8}) == 0.8
    with pytest.raises(ValueError):
        foundry._pass_rate("not a score")
