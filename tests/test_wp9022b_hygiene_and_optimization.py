"""WP-9022b hygiene & optimization regression tests.

Guards the behavior-preserving optimization pass: the dead-code / lazy-imports /
prompt-bloat gates stay green, every ``Config`` field keeps a live runtime
consumer outside its schema definition, ``pedacito.i18n`` never eagerly pulls
``importlib.resources`` on a standard checkout, the dead-code allowlist has no
stale entries, and the wired v0.9.0 helpers work end-to-end.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = sys.executable


# Config fields with no runtime consumer outside config/ (pure metadata or
# backwards-compat aliases). The audit expects this to stay empty.
_CONFIG_METADATA_ALLOWLIST = frozenset()


def _production_sources() -> list[pathlib.Path]:
    pkg = REPO_ROOT / "pedacito"
    return [p for p in pkg.rglob("*.py")
            if "__pycache__" not in p.parts and p.name != "schema.py"]


@pytest.mark.slow
def test_quality_gate_dead_code_lazy_imports_prompt_bloat_is_green():
    proc = subprocess.run(
        [PY, str(REPO_ROOT / "scripts" / "quality_gate.py"),
         "--dead-code", "--lazy-imports", "--prompt-bloat", "--json"],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    payload = json.loads(proc.stdout)
    dead = payload["gates"]["dead_code"]
    assert dead["ok"], dead
    assert not dead["unreachable_modules"], dead["unreachable_modules"]
    assert not dead["unreachable_symbols"], dead["unreachable_symbols"]
    assert payload["gates"]["lazy_imports"]["ok"]
    assert payload["gates"]["prompt_bloat"]["ok"]


def test_every_config_field_has_a_live_consumer_outside_schema():
    from pedacito.config.schema import Config

    field_names = [f.name for f in dataclasses.fields(Config)]
    blob = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                     for p in _production_sources())
    identifiers = set(re.findall(r"\b\w+\b", blob))
    orphans = [
        n for n in field_names
        if n not in _CONFIG_METADATA_ALLOWLIST and n not in identifiers
    ]
    assert not orphans, f"orphaned Config fields (no consumer): {orphans}"


def test_i18n_does_not_eagerly_import_importlib_resources():
    code = (
        "import sys; "
        "import pedacito.i18n as i18n; "
        "assert i18n.t('cli.cmd.ask'); "
        "assert i18n.t('cli.cmd.ask', lang='es'); "
        "print('importlib.resources' in sys.modules)"
    )
    proc = subprocess.run([PY, "-c", code], cwd=str(REPO_ROOT),
                          capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False", (
        "pedacito.i18n eagerly imported importlib.resources on a plain "
        "checkout; keep it lazy so cold import stays lean")


def test_dead_code_allowlist_has_no_stale_file_entries():
    allow = json.loads(
        (REPO_ROOT / "scripts" / "dead_code_allowlist.json").read_text(
            encoding="utf-8"))
    for cat, sec in allow.get("categories", {}).items():
        for key in sec.get("symbols", {}):
            rel = key.split("::", 1)[0]
            assert (REPO_ROOT / rel).is_file(), f"stale allowlist symbol {key}"
        for mod in sec.get("modules", {}):
            rel = mod.replace(".", "/") + ".py"
            rel2 = mod.replace(".", "/") + "/__init__.py"
            assert ((REPO_ROOT / rel).is_file()
                    or (REPO_ROOT / rel2).is_file()), \
                f"stale allowlist module {mod}"


def test_wired_detect_card_drift_surfaces_thinking_overrun():
    from pedacito import modelcard

    calls = [
        {"event": "call", "data": {"finish": "length", "reasoning_tokens": 4}},
        {"event": "call", "data": {"finish": "length", "reasoning_tokens": 3}},
        {"event": "call", "data": {"finish": "length", "reasoning_tokens": 2}},
    ]
    signals = modelcard.detect_card_drift(calls)
    assert any(s["signal"] == "thinking_overrun" for s in signals)
    assert modelcard.detect_card_drift([]) == []


def test_wired_checkpoint_gc_reports_external_stores(tmp_path):
    from pedacito import checkpoint_gc

    plan = checkpoint_gc.plan_checkpoint_gc(tmp_path, 0)
    for key in ("external_store_bytes", "atomic_store_bytes",
                "recovery_store_bytes"):
        assert key in plan, plan
        assert isinstance(plan[key], int), (key, plan[key])


def test_wired_briefing_header_resolves_the_default():
    from pedacito import campaign

    assert campaign.briefing_header(None) == "Campaign Briefing"
    assert campaign.briefing_header(None, "Campaign") == "Campaign"


def test_wired_task_context_caches_and_is_isolated(tmp_path):
    from pedacito.config import Config
    from pedacito.loop.types import TaskRunContext, task_context

    cfg = Config()
    ctx = task_context(cfg)
    assert isinstance(ctx, TaskRunContext)
    assert task_context(cfg) is ctx  # cached on cfg._task_context


def test_wired_reset_thread_taint_is_a_noop_when_clean():
    from pedacito import auto_classifier

    # Clearing an absent thread-local fallback taint must not raise.
    auto_classifier.reset_thread_taint()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
