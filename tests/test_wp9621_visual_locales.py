"""WP-9621 seven-catalog parity and actual EN/ES visual rendering.

These are deterministic catalog/TUI/JS checks, not live Playwright, native Qt,
or PTY captures; no capture is claimed by this module.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from pedacito import i18n
from tests.test_wp9621_visual_common import (
    cfg_for, forbid_model, policy_json, project, stored_session, transcript,
    tui_session,
)

ROOT = Path(__file__).resolve().parents[1]
CODES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

CLI_EN = {
    "cli.cmd.cutover": "owner-only session cutover chain: preview, save, confirm, cancel, edit, disable, status and resume",
    "cli.cutover.opt.action": "status (default), preview, save, confirm, cancel, edit, disable or resume",
    "cli.cutover.opt.policy": "policy JSON document: a file path or inline JSON",
    "cli.cutover.opt.expected_revision": "expected current policy revision (compare-and-swap)",
    "cli.cutover.opt.stage": "explicit resulting stage for save/edit (0..len(rules))",
    "cli.cutover.opt.resume_stage": "monotonic resume stage for resume (may only advance)",
    "cli.cutover.opt.expected_stage_revision": "expected stage revision for resume",
    "cli.cutover.opt.session": "session whose canonical cutover ledger to operate on",
    "cli.cutover.opt.yes": "confirm the shown consequences without prompting",
    "cli.cutover.opt.json": "print the versioned JSON payload (zero inference)",
    "cli.cutover.opt.actor": "authenticated actor id recorded on owner mutations",
    "cli.cutover.opt.delegated": "present a delegated worker identity (rejected: owner-only)",
    "cli.cutover.opt.read_only": "present a read-only handle identity (rejected)",
    "cli.cutover.opt.project_controlled": "present a project-controlled identity (rejected)",
    "cli.cutover.status.no_chain": "No session cutover chain is enabled; the legacy dispatch path is in charge (zero inference).",
    "cli.cutover.status.header": "Session cutover chain: {state} (policy revision {rev}, stage {stage}/{stage_rev})",
    "cli.cutover.status.route": "Active route: {route} ({fingerprint})",
    "cli.cutover.status.initial": "Initial route: {route}",
    "cli.cutover.status.counters": "Counters:",
    "cli.cutover.status.next_trigger": "Next trigger: rule {rule} on {metric} {op} {threshold} -> {dest} (current {current}, evidence {evidence})",
    "cli.cutover.status.no_trigger": "Next trigger: none eligible yet.",
    "cli.cutover.status.pause": "Paused: {reason} — {message} (resumable: {resumable})",
    "cli.cutover.status.last_decision": "Last decision: {code} ({src} -> {dst}, max liability {liab})",
    "cli.cutover.status.caps": "Independent caps (always enforced, even after cutover):",
    "cli.cutover.status.inference": "Inference calls: {n} (viewing/refresh is zero inference)",
    "cli.cutover.preview.ok": "Policy preview: valid. Consequences:",
    "cli.cutover.preview.invalid": "Policy preview: INVALID — no state was changed.",
    "cli.cutover.preview.stages": "Initial stage {stage} on route {route}; rules advance stages monotonically:",
    "cli.cutover.preview.destination": "Destination {route}: {provider}/{model} @ {endpoint} (local: {local}, credential ready: {ready}, in ${pin}/Mtok, out ${pout}/Mtok, context {ctx}, max output {maxout})",
    "cli.cutover.preview.spend_preserved": "Previously incurred spend and liability are preserved.",
    "cli.cutover.preview.caps_preserved": "Independent hard caps remain enforced on every destination.",
    "cli.cutover.preview.inference": "Inference calls: {n} (preview is zero inference)",
    "cli.cutover.confirm.prompt": "Apply this cutover policy to the canonical ledger? [y/N] ",
    "cli.cutover.confirm.required": "Consequences shown; nothing was saved. Re-run with --yes (or `cutover confirm --yes`) to apply.",
    "cli.cutover.save.ok": "Cutover policy saved: revision {rev}, stage {stage} on route {route}.",
    "cli.cutover.edit.ok": "Cutover policy edited: revision {rev}, resulting stage {stage} on route {route}.",
    "cli.cutover.disable.ok": "Cutover chain disabled at revision {rev}; history, liability and hard caps are preserved.",
    "cli.cutover.resume.ok": "Cutover resumed: stage {stage} on route {route}.",
    "cli.cutover.resume.paused": "Resume did not complete; still paused: {message}",
    "cli.cutover.cancel.ok": "Cutover draft cancelled; no state changed and no inference was called.",
    "cli.cutover.error.root": "cutover: project root not found: {root}",
}

VISUAL_KEYS = {
    "tui.cutover.title", "tui.cutover.current_stage",
    "tui.cutover.trigger_eligible", "tui.cutover.reason",
    "tui.cutover.permitted_data", "tui.cutover.handoff_cost",
    "tui.cutover.draft_ready", "tui.cutover.disable_preview",
    "tui.cutover.no_draft", "tui.cutover.error", "tui.cutover.reasons",
    "tui.cutover.pause_reason",
    "gui.cutover.title", "gui.cutover.open", "gui.cutover.unknown",
    "gui.cutover.unavailable", "gui.cutover.enabled", "gui.cutover.disabled",
    "gui.cutover.current_stage", "gui.cutover.counter",
    "gui.cutover.trigger_eligible", "gui.cutover.reason",
    "gui.cutover.permitted_data", "gui.cutover.handoff_cost",
    "gui.cutover.error", "gui.cutover.policy",
    "gui.cutover.expected_revision", "gui.cutover.stage",
    "gui.cutover.expected_stage_revision", "gui.cutover.resume_stage",
    "gui.cutover.preview", "gui.cutover.preview_edit", "gui.cutover.edit",
    "gui.cutover.edit_loaded", "gui.cutover.confirm", "gui.cutover.confirmed",
    "gui.cutover.cancel", "gui.cutover.disable", "gui.cutover.resume",
    "gui.cutover.refresh", "gui.cutover.zero_inference", "gui.cutover.actions",
}
NEW_KEYS = set(CLI_EN) | VISUAL_KEYS
VALUES = {
    "state": "enabled", "rev": 3, "stage": 1, "stage_rev": 4,
    "route": "neon", "fingerprint": "sha256:abc", "rule": "ctx",
    "metric": "next_input_tokens", "op": "gte", "threshold": 270000,
    "dest": "flash", "current": 123, "evidence": "exact",
    "reason": "credential_missing", "message": "Restore credential",
    "resumable": True, "code": "stale_decision", "src": "astra",
    "dst": "neon", "liab": "$1.000000", "n": 0, "local": True,
    "ready": True, "pin": 1.0, "pout": 2.0, "ctx": 400000,
    "maxout": 200, "provider": "openai", "model": "neon-model",
    "endpoint": "http://127.0.0.1:9/v1", "root": "/tmp/project",
    "eligible": False, "name": "cumulative_input_tokens", "value": 123,
    "reasons": "old_revision", "context": 400000, "price": 1.0,
}


def _catalog(code: str) -> dict[str, str]:
    return json.loads((ROOT / f"pedacito/locales/{code}.json").read_text(encoding="utf-8"))


def test_all_83_new_keys_and_exact_machine_handoff_english_fallbacks():
    assert len(CLI_EN) == 41
    assert len(VISUAL_KEYS) == 42
    assert len(NEW_KEYS) == 83
    english = _catalog("en")
    assert {key: english.get(key) for key in CLI_EN} == CLI_EN
    assert NEW_KEYS <= set(english)


@pytest.mark.parametrize("code", CODES)
def test_seven_catalog_key_and_placeholder_parity(code):
    english = _catalog("en")
    catalog = _catalog(code)
    assert set(catalog) == set(english)
    assert NEW_KEYS <= set(catalog)
    mismatched = [
        key for key in english
        if set(PLACEHOLDER.findall(english[key])) != set(PLACEHOLDER.findall(catalog[key]))
    ]
    assert not mismatched, mismatched


@pytest.mark.parametrize("lang", ("en", "es"))
def test_every_new_key_renders_without_raw_key_or_placeholders(lang):
    for key in sorted(NEW_KEYS):
        rendered = i18n.t(key, lang=lang, **VALUES)
        assert rendered != key, (lang, key)
        assert rendered.strip(), (lang, key)
        assert not PLACEHOLDER.search(rendered), (lang, key, rendered)


def test_actual_en_es_labels_and_wp9619_labels_preserved():
    assert i18n.t("gui.cutover.title", lang="en") == "Session cutover"
    assert i18n.t("gui.cutover.title", lang="es") == "Cambio de sesión"
    assert i18n.t("gui.cutover.current_stage", lang="en", **VALUES).startswith("Current stage: 1")
    assert i18n.t("gui.cutover.current_stage", lang="es", **VALUES).startswith("Etapa actual: 1")
    assert i18n.t("cli.cutover.status.counters", lang="en") == "Counters:"
    assert i18n.t("cli.cutover.status.counters", lang="es") == "Contadores:"
    assert i18n.t("tui.usage.title", lang="en") == "Usage evidence"
    assert i18n.t("tui.usage.title", lang="es") == "Evidencia de uso"
    assert i18n.t("gui.usage.refresh", lang="en") == "Refresh"
    assert i18n.t("gui.usage.refresh", lang="es") == "Actualizar"
    assert i18n.t("usage.evidence.confirmed_zero", lang="es") == "cero confirmado"


@pytest.mark.parametrize("lang,title,stage,handoff", [
    ("en", "Session cutover", "Current stage:", "Handoff cost for astra: unknown"),
    ("es", "Cambio de sesión", "Etapa actual:", "Costo de traspaso para astra: desconocido"),
])
def test_real_tui_en_es_preview_confirm_status_rendering(
        tmp_path, monkeypatch, lang, title, stage, handoff):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid, width=100, lang=lang)
    forbid_model(monkeypatch)
    try:
        session.handle_line("/cutover preview " + policy_json())
        shown = transcript(session)
        assert title in shown
        assert handoff in shown
        session.handle_line("/cutover confirm")
        shown = transcript(session)
        assert stage in shown
        assert "evidence=exact" in shown or "evidencia=exact" in shown
        assert "inference" in shown.lower() or "inferencia" in shown.lower()
    finally:
        session.close()
