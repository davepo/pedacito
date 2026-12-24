"""WP-9619 usage-evidence locale contracts and rendered labels."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import i18n

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

# Keep this independent of the catalogs: these are the machine handoff values.
HANDOFF_CLI = {
    "cli.cmd.usage": "read-only usage and cost evidence report",
    "cli.usage.opt.scope": "report scope: session, tree, project, campaign or day",
    "cli.usage.opt.session": "session id for the usage scope",
    "cli.usage.opt.tree": "root task/tree id for the usage scope",
    "cli.usage.opt.project": "project ledger id for the usage scope",
    "cli.usage.opt.campaign": "campaign id for the usage scope",
    "cli.usage.opt.day": "attribute attempts to this calendar day",
    "cli.usage.opt.timezone": "IANA reporting timezone (default: UTC; enforcement stays UTC)",
    "cli.usage.opt.breakdown": "rollup breakdown(s): session, root, project, campaign, day, model, provider, upstream, role, attempt, or all",
    "cli.usage.opt.refresh": "re-read the durable ledger snapshot (read-only; never calls a model)",
    "cli.usage.opt.json": "print the redacted versioned JSON usage report",
    "cli.usage.opt.csv": "print attempt rows as injection-safe CSV",
    "cli.usage.opt.output": "write JSON/CSV/human output to PATH instead of stdout",
    "cli.usage.opt.legacy_receipt": "read a pre-WP-9619 receipt under this project's receipts/ directory conservatively",
    "cli.usage.header": "Usage report [{contract}] revision {revision} scope={scope} timezone={tz} freshness={freshness}",
    "cli.usage.coverage": "Coverage: dispatched={dispatched} complete={complete} partial={partial} missing={missing} unattributed={unattributed} pre_dispatch_refusals_excluded={excluded}",
    "cli.usage.context": "Context occupancy",
    "cli.usage.cumulative": "Cumulative tokens",
    "cli.usage.cost": "Known cost",
    "cli.usage.pending": "Pending maximum liability",
    "cli.usage.flat_rate": "Flat-rate quota",
    "cli.usage.local": "Local usage",
    "cli.usage.provisional": "Provisional",
    "cli.usage.missing_receipts": "Missing receipts",
    "cli.usage.corrections": "Corrections: {count}",
    "cli.usage.headroom": "Headroom",
    "cli.usage.attempts": "Attempts:",
    "cli.usage.error": "usage: project root not found",
}

VISUAL_FALLBACKS = {
    "tui.usage.title": "Usage evidence",
    "tui.usage.scope": "Scope: {scope}",
    "tui.usage.detail": "Attempt detail",
    "tui.usage.empty": "No dispatched attempts in this scope",
    "tui.usage.error": "Usage evidence unavailable: {error}",
    "gui.usage.title": "Usage evidence",
    "gui.usage.detail": "Detail",
    "gui.usage.export": "Export",
    "gui.usage.refresh": "Refresh",
    "gui.usage.empty": "No usage evidence yet",
    "gui.usage.error": "Usage evidence unavailable: {error}",
    "gui.usage.unauthorized": "Not authorized for this session",
    "gui.usage.coverage": "Coverage",
    "gui.usage.corrections": "Corrections",
    "gui.usage.headroom": "Headroom",
    "gui.usage.protected": "Protected allocations",
    "gui.usage.attempts": "Attempts",
}

EVIDENCE_LABELS = {
    "usage.evidence.unknown": "unknown",
    "usage.evidence.at_least": "at least",
    "usage.evidence.provisional": "provisional",
    "usage.evidence.pending": "pending",
    "usage.evidence.calculated": "calculated",
    "usage.evidence.reported": "reported",
    "usage.evidence.provider_corrected": "provider-corrected",
    "usage.evidence.invoice_matched": "invoice-matched",
    "usage.evidence.flat_rate": "flat-rate",
    "usage.evidence.local": "local",
    "usage.evidence.confirmed_zero": "confirmed zero",
    "usage.evidence.confirmed": "confirmed",
    "usage.evidence.legacy_unverified": "legacy/unverified",
}

TRANSLATED_EVIDENCE_LABELS = {
    "es": {
        "unknown": "desconocido", "at_least": "al menos",
        "provisional": "provisional", "pending": "pendiente",
        "calculated": "calculado", "reported": "reportado",
        "provider_corrected": "corregido por el proveedor",
        "invoice_matched": "conciliado con factura", "flat_rate": "tarifa plana",
        "local": "local", "confirmed_zero": "cero confirmado",
        "confirmed": "confirmado", "legacy_unverified": "heredado/sin verificar",
    },
    "de": {
        "unknown": "unbekannt", "at_least": "mindestens",
        "provisional": "vorläufig", "pending": "ausstehend",
        "calculated": "berechnet", "reported": "gemeldet",
        "provider_corrected": "vom Anbieter korrigiert",
        "invoice_matched": "mit Rechnung abgeglichen", "flat_rate": "Pauschaltarif",
        "local": "lokal", "confirmed_zero": "bestätigter Nullbetrag",
        "confirmed": "bestätigt", "legacy_unverified": "Legacy/unbestätigt",
    },
    "fr": {
        "unknown": "inconnu", "at_least": "au moins",
        "provisional": "provisoire", "pending": "en attente",
        "calculated": "calculé", "reported": "déclaré",
        "provider_corrected": "corrigé par le fournisseur",
        "invoice_matched": "rapproché de la facture", "flat_rate": "forfait",
        "local": "local", "confirmed_zero": "zéro confirmé",
        "confirmed": "confirmé", "legacy_unverified": "hérité/non vérifié",
    },
    "ja": {
        "unknown": "不明", "at_least": "少なくとも", "provisional": "暫定",
        "pending": "保留中", "calculated": "計算値", "reported": "報告済み",
        "provider_corrected": "プロバイダー訂正済み",
        "invoice_matched": "請求書照合済み", "flat_rate": "定額",
        "local": "ローカル", "confirmed_zero": "確定ゼロ", "confirmed": "確定",
        "legacy_unverified": "レガシー／未検証",
    },
    "pt-br": {
        "unknown": "desconhecido", "at_least": "pelo menos",
        "provisional": "provisório", "pending": "pendente",
        "calculated": "calculado", "reported": "informado",
        "provider_corrected": "corrigido pelo provedor",
        "invoice_matched": "conciliado com a fatura", "flat_rate": "tarifa fixa",
        "local": "local", "confirmed_zero": "zero confirmado",
        "confirmed": "confirmado", "legacy_unverified": "legado/não verificado",
    },
    "zh": {
        "unknown": "未知", "at_least": "至少", "provisional": "临时",
        "pending": "待定", "calculated": "计算得出", "reported": "提供商报告",
        "provider_corrected": "提供商已更正", "invoice_matched": "已与发票核对",
        "flat_rate": "固定费率", "local": "本地",
        "confirmed_zero": "已确认零费用", "confirmed": "已确认",
        "legacy_unverified": "旧版／未验证",
    },
}

NEW_KEYS = {**HANDOFF_CLI, **VISUAL_FALLBACKS, **EVIDENCE_LABELS}


def _catalog(code: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def _placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER.findall(text))


@pytest.mark.parametrize("code", CODES)
def test_wp9619_catalog_key_set_and_placeholder_parity(code):
    english = _catalog("en")
    catalog = _catalog(code)
    assert set(catalog) == set(english), {
        "missing": sorted(set(english) - set(catalog)),
        "extra": sorted(set(catalog) - set(english)),
    }
    mismatched = [
        key for key in english
        if _placeholders(english[key]) != _placeholders(catalog[key])
    ]
    assert not mismatched, mismatched


@pytest.mark.parametrize("code", CODES)
def test_every_wp9619_key_is_shipped(code):
    catalog = _catalog(code)
    assert set(NEW_KEYS) <= set(catalog), sorted(set(NEW_KEYS) - set(catalog))


def test_english_handoff_and_visual_fallbacks_are_exact():
    catalog = _catalog("en")
    assert {key: catalog.get(key) for key in HANDOFF_CLI} == HANDOFF_CLI
    assert {key: catalog.get(key) for key in VISUAL_FALLBACKS} == VISUAL_FALLBACKS
    assert {key: catalog.get(key) for key in EVIDENCE_LABELS} == EVIDENCE_LABELS


@pytest.mark.parametrize("code", CODES)
def test_canonical_evidence_keys_have_exact_locale_labels(code):
    catalog = _catalog(code)
    expected = EVIDENCE_LABELS if code == "en" else {
        f"usage.evidence.{key}": value
        for key, value in TRANSLATED_EVIDENCE_LABELS[code].items()
    }
    assert set(expected) == set(EVIDENCE_LABELS)
    assert {key: catalog[key] for key in EVIDENCE_LABELS} == expected
    for key, label in expected.items():
        assert i18n.t(key, lang=code) == label
    if code != "en":
        for key in ("unknown", "at_least", "calculated", "provider_corrected"):
            catalog_key = f"usage.evidence.{key}"
            assert catalog[catalog_key] != EVIDENCE_LABELS[catalog_key]


@pytest.mark.parametrize("code", COMMUNITY_CODES)
def test_community_catalogs_remain_translated_not_copied(code):
    english = _catalog("en")
    catalog = _catalog(code)
    identical = [key for key in english if english[key] == catalog[key]]
    assert len(identical) / len(english) < 0.10, identical[:25]


HEADER_VALUES = {
    "contract": "wp9619.usage-report.v1",
    "revision": 7,
    "scope": "session",
    "tz": "UTC",
    "freshness": "fresh",
}
COVERAGE_VALUES = {
    "dispatched": 8,
    "complete": 5,
    "partial": 2,
    "missing": 1,
    "unattributed": 0,
    "excluded": 3,
}

# Each case is (key, formatting values, English rendering, Spanish rendering).
RENDER_CASES = (
    ("cli.cmd.usage", {},
     "read-only usage and cost evidence report",
     "informe de uso y evidencia de costos de solo lectura"),
    ("cli.usage.opt.scope", {},
     "report scope: session, tree, project, campaign or day",
     "ámbito del informe: session, tree, project, campaign o day"),
    ("cli.usage.header", HEADER_VALUES,
     "Usage report [wp9619.usage-report.v1] revision 7 scope=session timezone=UTC freshness=fresh",
     "Informe de uso [wp9619.usage-report.v1] revisión 7 ámbito=session zona horaria=UTC actualidad=fresh"),
    ("cli.usage.coverage", COVERAGE_VALUES,
     "Coverage: dispatched=8 complete=5 partial=2 missing=1 unattributed=0 pre_dispatch_refusals_excluded=3",
     "Cobertura: dispatched=8 complete=5 partial=2 missing=1 unattributed=0 pre_dispatch_refusals_excluded=3"),
    ("cli.usage.corrections", {"count": 4},
     "Corrections: 4", "Correcciones: 4"),
    ("cli.usage.context", {}, "Context occupancy", "Ocupación del contexto"),
    ("cli.usage.cost", {}, "Known cost", "Costo conocido"),
    ("tui.usage.title", {}, "Usage evidence", "Evidencia de uso"),
    ("tui.usage.scope", {"scope": "tree"}, "Scope: tree", "Ámbito: tree"),
    ("tui.usage.detail", {}, "Attempt detail", "Detalle del intento"),
    ("tui.usage.empty", {}, "No dispatched attempts in this scope",
     "No hay intentos despachados en este ámbito"),
    ("tui.usage.error", {"error": "boom"},
     "Usage evidence unavailable: boom", "Evidencia de uso no disponible: boom"),
    ("gui.usage.title", {}, "Usage evidence", "Evidencia de uso"),
    ("gui.usage.detail", {}, "Detail", "Detalle"),
    ("gui.usage.export", {}, "Export", "Exportar"),
    ("gui.usage.refresh", {}, "Refresh", "Actualizar"),
    ("gui.usage.empty", {}, "No usage evidence yet", "Aún no hay evidencia de uso"),
    ("gui.usage.error", {"error": "boom"},
     "Usage evidence unavailable: boom", "Evidencia de uso no disponible: boom"),
    ("gui.usage.unauthorized", {}, "Not authorized for this session",
     "No autorizado para esta sesión"),
    ("gui.usage.coverage", {}, "Coverage", "Cobertura"),
    ("gui.usage.corrections", {}, "Corrections", "Correcciones"),
    ("gui.usage.headroom", {}, "Headroom", "Margen disponible"),
    ("gui.usage.protected", {}, "Protected allocations", "Asignaciones protegidas"),
    ("gui.usage.attempts", {}, "Attempts", "Intentos"),
)


@pytest.mark.parametrize("lang", ("en", "es"))
def test_usage_labels_and_placeholders_render_through_i18n(lang):
    for key, values, english, spanish in RENDER_CASES:
        expected = english if lang == "en" else spanish
        assert i18n.t(key, lang=lang, **values) == expected, (lang, key)


@pytest.mark.parametrize("lang", ("en", "es"))
def test_all_evidence_labels_render_through_i18n(lang):
    spanish = TRANSLATED_EVIDENCE_LABELS["es"]
    for key, english in EVIDENCE_LABELS.items():
        evidence_key = key.removeprefix("usage.evidence.")
        expected = english if lang == "en" else spanish[evidence_key]
        assert i18n.t(key, lang=lang) == expected, (lang, key)
