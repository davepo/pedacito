// pedacito gui view -- Model policy preview/save/cancel/reload panel.
// Validation and dry-run only: no inference, calibration or network probes.
import { PDC } from '../app.js';

const h = (...args) => PDC.h(...args);
const t = (key, vars, fb) => (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
const MODE_ORDER = ['economy', 'balanced', 'performance', 'fixed_model', 'hybrid', 'custom'];
const MODE_LABELS = {
  economy: 'Economy',
  balanced: 'Balanced',
  performance: 'Performance',
  fixed_model: 'Fixed model',
  hybrid: 'Hybrid',
  custom: 'Custom',
};

const POLICY = {
  data: null,
  draft: null,
  preview: null,
  loading: false,
  busy: false,
  busyAction: '',
  error: '',
  message: '',
  conflict: null,
  focusId: '',
};

function resetPolicy() {
  POLICY.data = null;
  POLICY.draft = null;
  POLICY.preview = null;
  POLICY.loading = false;
  POLICY.busy = false;
  POLICY.busyAction = '';
  POLICY.error = '';
  POLICY.message = '';
  POLICY.conflict = null;
  POLICY.focusId = '';
}

function draftFrom(data) {
  const src = data || {};
  let rules = src.rules;
  if (!Array.isArray(rules)) rules = [];
  return {
    mode: String(src.mode || ''),
    pin: String(src.pin || ''),
    override: String(src.override || ''),
    rulesText: JSON.stringify(rules, null, 2),
    hybridConsent: !!src.hybrid_consent,
    hybridConsentProvider: String(src.hybrid_consent_provider || ''),
    hybridRevoked: !!src.hybrid_consent_revoked,
  };
}

function draftPayload(draft) {
  const d = draft || {};
  let rules = [];
  const raw = String(d.rulesText || '').trim();
  if (raw) {
    try {
      rules = JSON.parse(raw);
    } catch (err) {
      throw new Error('Custom rules must be valid JSON: ' + ((err && err.message) || 'parse error'));
    }
    if (!Array.isArray(rules)) throw new Error('Custom rules must be a JSON list.');
  }
  return {
    model_policy_mode: String(d.mode || '').trim().toLowerCase(),
    model_policy_pin: String(d.pin || '').trim(),
    model_policy_override: String(d.override || '').trim(),
    model_policy_rules: rules,
    hybrid_consent: !!d.hybridConsent,
    hybrid_consent_revoked: !!d.hybridRevoked,
    hybrid_consent_provider: String(d.hybridConsentProvider || '').trim(),
  };
}

function isDirty() {
  if (!POLICY.draft || !POLICY.data) return !!(POLICY.draft && (
    POLICY.draft.mode || POLICY.draft.pin || POLICY.draft.override
    || POLICY.draft.rulesText.trim() !== '[]' || POLICY.draft.hybridConsent
    || POLICY.draft.hybridConsentProvider || POLICY.draft.hybridRevoked));
  const saved = draftFrom(POLICY.data);
  const d = POLICY.draft;
  return d.mode !== saved.mode || d.pin !== saved.pin
    || d.override !== saved.override || d.rulesText !== saved.rulesText
    || d.hybridConsent !== saved.hybridConsent
    || d.hybridConsentProvider !== saved.hybridConsentProvider
    || d.hybridRevoked !== saved.hybridRevoked;
}

function currentResolved() {
  if (POLICY.preview && POLICY.preview.resolved) {
    return {
      resolved: POLICY.preview.resolved,
      recommendation: POLICY.preview.recommendation || null,
      modes: POLICY.preview.modes || (POLICY.data && POLICY.data.modes) || {},
      preview: true,
    };
  }
  if (POLICY.data && POLICY.data.resolved) {
    return {
      resolved: POLICY.data.resolved,
      recommendation: POLICY.data.recommendation || null,
      modes: POLICY.data.modes || {},
      preview: false,
    };
  }
  return {
    resolved: null,
    recommendation: null,
    modes: (POLICY.data && POLICY.data.modes) || {},
    preview: false,
  };
}

function rerender(ctx, focusId) {
  if (focusId) POLICY.focusId = focusId;
  if (typeof document === 'undefined' || !document.getElementById('policyPreviewPanel')) return;
  ctx.render();
  if (focusId) {
    POLICY.focusId = '';
    setTimeout(function () {
      const el = document.getElementById(focusId);
      if (el && typeof el.focus === 'function') {
        try { el.focus({ preventScroll: true }); } catch (err) { el.focus(); }
      }
    }, 20);
  }
}

function refreshSettingsData(ctx) {
  return PDC.api('/api/settings').then(function (d) {
    if (d && d.ok !== false && typeof ctx.applyData === 'function') ctx.applyData(d);
  }, function () {});
}

function loadPolicy(ctx, force, focusId) {
  if (POLICY.loading) return;
  if (!force && POLICY.data) return;
  POLICY.loading = true;
  POLICY.error = '';
  if (force) {
    POLICY.message = '';
    rerender(ctx);
  }
  PDC.api('/api/settings/policy').then(function (j) {
    POLICY.loading = false;
    if (!j || j.ok === false) {
      POLICY.error = (j && (j.detail || j.error)) || 'Could not load the model policy.';
      rerender(ctx, focusId || 'policyPreviewBtn');
      return;
    }
    POLICY.data = j;
    POLICY.draft = draftFrom(j);
    POLICY.preview = null;
    POLICY.conflict = null;
    if (force) {
      POLICY.message = 'Policy reloaded.';
      refreshSettingsData(ctx).then(function () {
        rerender(ctx, focusId || '');
      });
    } else {
      rerender(ctx, focusId || '');
    }
  }, function () {
    POLICY.loading = false;
    POLICY.error = 'The GUI server did not answer while loading the model policy.';
    rerender(ctx, focusId || 'policyPreviewBtn');
  });
}

function previewPolicy(ctx) {
  if (POLICY.busy || POLICY.loading) return;
  let payload;
  try {
    payload = draftPayload(POLICY.draft);
  } catch (err) {
    POLICY.error = err.message || 'Invalid policy draft.';
    POLICY.message = '';
    rerender(ctx, 'policyRules');
    return;
  }
  POLICY.busy = true;
  POLICY.busyAction = 'preview';
  POLICY.error = '';
  POLICY.message = '';
  POLICY.conflict = null;
  rerender(ctx, 'policyPreviewBtn');
  PDC.api('/api/settings/policy/preview', payload).then(function (j) {
    POLICY.busy = false;
    POLICY.busyAction = '';
    if (!j || j.ok === false) {
      POLICY.preview = null;
      POLICY.error = (j && (j.detail || j.error)) || 'Could not preview the policy.';
      rerender(ctx, 'policyPreviewBtn');
      return;
    }
    POLICY.preview = j;
    POLICY.error = '';
    POLICY.message = 'Preview updated (not saved).';
    rerender(ctx, 'policyPreviewBtn');
  }, function () {
    POLICY.busy = false;
    POLICY.busyAction = '';
    POLICY.error = 'The GUI server did not answer while previewing the policy.';
    rerender(ctx, 'policyPreviewBtn');
  });
}

function savePolicy(ctx, extraPayload, message, focusId) {
  if (POLICY.busy || POLICY.loading) return;
  let payload;
  try {
    payload = Object.assign(draftPayload(POLICY.draft), extraPayload || {});
  } catch (err) {
    POLICY.error = err.message || 'Invalid policy draft.';
    POLICY.message = '';
    rerender(ctx, 'policyRules');
    return;
  }
  const rev = typeof ctx.revision === 'function' ? ctx.revision() : '';
  if (rev) payload.expected_revision = rev;
  POLICY.busy = true;
  POLICY.busyAction = focusId === 'policyRevokeBtn' ? 'revoke' : 'save';
  POLICY.error = '';
  POLICY.message = '';
  POLICY.conflict = null;
  rerender(ctx, focusId || 'policySaveBtn');
  PDC.api('/api/settings/policy', payload).then(function (j) {
    POLICY.busy = false;
    POLICY.busyAction = '';
    if (j && j._status === 409 && j.stale) {
      POLICY.conflict = {
        detail: j.detail || 'The config changed on disk.',
        expectedRevision: j.expected_revision || rev,
        currentRevision: j.current_revision || '',
      };
      POLICY.error = POLICY.conflict.detail;
      rerender(ctx, 'policyReloadBtn');
      return;
    }
    if (!j || j.ok === false) {
      POLICY.error = (j && (j.detail || j.error)) || 'Could not save the policy.';
      rerender(ctx, 'policySaveBtn');
      return;
    }
    POLICY.data = j;
    POLICY.draft = draftFrom(j);
    POLICY.preview = null;
    POLICY.conflict = null;
    POLICY.error = '';
    POLICY.message = message || 'Policy saved.';
    if (j.user_revision && typeof ctx.syncRevision === 'function') {
      ctx.syncRevision(j.user_revision);
    }
    refreshSettingsData(ctx).then(function () {
      rerender(ctx, focusId || 'policyPreviewBtn');
    });
    if (PDC.toast) PDC.toast(POLICY.message);
  }, function () {
    POLICY.busy = false;
    POLICY.busyAction = '';
    POLICY.error = 'The GUI server did not answer while saving the policy.';
    rerender(ctx, focusId || 'policySaveBtn');
  });
}

function revokeDestination(ctx) {
  if (POLICY.busy || POLICY.loading || !POLICY.draft) return;
  const provider = String(POLICY.draft.hybridConsentProvider
    || (POLICY.data && POLICY.data.hybrid_consent_provider) || '').trim();
  const prevDraft = Object.assign({}, POLICY.draft);
  POLICY.draft.hybridRevoked = true;
  POLICY.draft.hybridConsentProvider = provider;
  const payload = {
    hybrid_consent_revoked: true,
    hybrid_consent_provider: provider,
  };
  const rev = typeof ctx.revision === 'function' ? ctx.revision() : '';
  if (rev) payload.expected_revision = rev;
  POLICY.busy = true;
  POLICY.busyAction = 'revoke';
  POLICY.error = '';
  POLICY.message = '';
  POLICY.conflict = null;
  rerender(ctx, 'policyRevokeBtn');
  PDC.api('/api/settings/policy', payload).then(function (j) {
    POLICY.busy = false;
    POLICY.busyAction = '';
    if (j && j._status === 409 && j.stale) {
      POLICY.conflict = {
        detail: j.detail || 'The config changed on disk.',
        expectedRevision: j.expected_revision || rev,
        currentRevision: j.current_revision || '',
      };
      POLICY.error = POLICY.conflict.detail;
      rerender(ctx, 'policyReloadBtn');
      return;
    }
    if (!j || j.ok === false) {
      POLICY.error = (j && (j.detail || j.error)) || 'Could not revoke the destination.';
      rerender(ctx, 'policyRevokeBtn');
      return;
    }
    POLICY.data = j;
    const fresh = draftFrom(j);
    fresh.mode = prevDraft.mode;
    fresh.pin = prevDraft.pin;
    fresh.override = prevDraft.override;
    fresh.rulesText = prevDraft.rulesText;
    fresh.hybridConsent = prevDraft.hybridConsent;
    fresh.hybridRevoked = true;
    fresh.hybridConsentProvider = provider;
    POLICY.draft = fresh;
    POLICY.preview = null;
    POLICY.conflict = null;
    POLICY.error = '';
    POLICY.message = provider
      ? 'Destination revoked (' + provider + '): hosted rescue is blocked.'
      : 'Consent revoked: hosted rescue is blocked.';
    if (j.user_revision && typeof ctx.syncRevision === 'function') {
      ctx.syncRevision(j.user_revision);
    }
    refreshSettingsData(ctx).then(function () {
      rerender(ctx, 'policyRevokeBtn');
    });
    if (PDC.toast) PDC.toast(POLICY.message);
  }, function () {
    POLICY.busy = false;
    POLICY.busyAction = '';
    POLICY.error = 'The GUI server did not answer while revoking the destination.';
    rerender(ctx, 'policyRevokeBtn');
  });
}

function cancelPolicy(ctx) {
  if (POLICY.busy || POLICY.loading) return;
  if (POLICY.data) POLICY.draft = draftFrom(POLICY.data);
  POLICY.preview = null;
  POLICY.conflict = null;
  POLICY.error = '';
  POLICY.message = 'Draft changes discarded.';
  rerender(ctx, 'policyPreviewBtn');
}

function pickBenchmarkEvidence() {
  const keys = ['benchmark_evidence', 'cost_benchmark', 'measured_benchmark_evidence', 'model_card_evidence'];
  function search(obj, depth) {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj) || depth > 3) return null;
    for (let i = 0; i < keys.length; i++) {
      const v = obj[keys[i]];
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        return (v.report && typeof v.report === 'object' && !Array.isArray(v.report)) ? v.report : v;
      }
    }
    const nested = [obj.resolved, obj.decision, obj.recommendation, obj.evidence, obj.cost];
    for (let j = 0; j < nested.length; j++) {
      const hit = search(nested[j], depth + 1);
      if (hit) return hit;
    }
    return null;
  }
  const sources = [POLICY.preview, POLICY.data];
  for (let i = 0; i < sources.length; i++) {
    const hit = search(sources[i], 0);
    if (hit) return hit;
  }
  return null;
}

function benchmarkEvidenceView(ev) {
  if (!ev || typeof ev !== 'object' || Array.isArray(ev)) return null;
  const summary = (ev.summary && typeof ev.summary === 'object') ? ev.summary : {};
  const candidates = [
    ev.effective_multiplier, ev.effective_cost_multiplier,
    summary.effective_cost_multiplier, summary.effective_multiplier,
  ];
  let mult = null;
  for (let i = 0; i < candidates.length; i++) {
    const raw = candidates[i];
    if (raw === null || raw === undefined || raw === '') continue;
    const n = Number(raw);
    if (isFinite(n)) { mult = n; break; }
  }
  const measuredAt = String(ev.measured_at || ev.measuredAt || '').trim();
  const suite = String(ev.workload_suite || ev.fixture || ev.suite || '').trim();
  const simulated = (typeof ev.simulated === 'boolean') ? ev.simulated : null;
  if (mult == null && !measuredAt && !suite && simulated == null) return null;
  return { mult: mult, measuredAt: measuredAt, suite: suite, simulated: simulated };
}

function paintModeDetail(box, mode) {
  const modes = currentResolved().modes || {};
  const spec = modes[mode] || {};
  PDC.clear(box);
  box.appendChild(h('div', { class: 'policy-kv' },
    h('b', { text: 'Mode preview: ' + (spec.label || MODE_LABELS[mode] || mode || 'None') }),
    h('span', { class: 'muted small-text', text: mode ? (' (' + mode + ')') : '' })));
  if (!mode) {
    box.appendChild(h('div', { class: 'muted small-text', text: t('settings.policy.explicit_profile_note', null, 'Explicit profile (default — uses the model you pick). Policy modes below are optional automatic routing tools.') }));
    return;
  }
  function line(label, value) {
    if (value === undefined || value === null || value === '') return;
    const text = Array.isArray(value) ? value.join('; ') : String(value);
    box.appendChild(h('div', { class: 'policy-kv' },
      h('b', { text: label + ': ' }), h('span', { text: text })));
  }
  line('Cost posture', spec.cost_posture);
  line('Allowed routes', spec.allowed_routes);
  line('Trade-offs', spec.tradeoffs);
  line('Requires', spec.requires);
  line('Hard invariants', spec.invariants);
  box.appendChild(h('div', { class: 'policy-kv muted small-text', text: 'No silent fallback: a denied or unavailable route stays blocked; no mode overrides local-only, grants, privacy, deadlines or spend ceilings.' }));
}

function paintResult(box) {
  PDC.clear(box);
  const cur = currentResolved();
  const resolved = cur.resolved;
  const rec = cur.recommendation;
  const decision = resolved && resolved.decision;
  const reasons = (decision && decision.reasons) || [];
  const dirtyNow = isDirty();
  const source = cur.preview ? 'Policy preview result (not saved)' : 'Saved policy resolution';
  box.appendChild(h('div', { class: 'policy-subhead', text: source }));
  if (dirtyNow && !cur.preview) {
    box.appendChild(h('div', { class: 'policy-kv muted small-text', text: 'Draft changed. Press Preview policy to check the draft; the saved state is shown below.' }));
  }
  if (resolved && resolved.error) {
    box.appendChild(h('div', { class: 'note-box err', role: 'alert', text: resolved.error }));
  } else if (!resolved) {
    const mode = POLICY.draft && POLICY.draft.mode;
    box.appendChild(h('div', { class: 'policy-kv muted', text: mode
      ? 'No saved resolution yet for this draft mode; press Preview policy.'
      : t('settings.policy.explicit_profile_note', null, 'Explicit profile (default — uses the model you pick). Policy modes below are optional automatic routing tools.') }));
  } else {
    const allowed = !!resolved.allowed;
    box.appendChild(h('div', { class: 'policy-kv' },
      h('b', { text: 'Decision: ' }),
      h('span', { class: allowed ? 'policy-ok' : 'policy-bad', text: allowed ? 'allowed' : 'blocked (no silent fallback)' })));
    if (resolved.route) {
      box.appendChild(h('div', { class: 'policy-kv' },
        h('b', { text: 'Route: ' }),
        h('span', { text: resolved.route.key + (resolved.route.local ? ' (local)' : ' (hosted)') })));
    } else if (decision && decision.route) {
      box.appendChild(h('div', { class: 'policy-kv' }, h('b', { text: 'Route: ' }), h('span', { text: decision.route })));
    }
    if (resolved.profile) box.appendChild(h('div', { class: 'policy-kv' }, h('b', { text: 'Profile: ' }), h('span', { text: resolved.profile })));
    if (reasons.length) box.appendChild(h('div', { class: 'policy-kv' }, h('b', { text: 'Reasons: ' }), h('span', { text: reasons.join(', ') })));
    if (decision && decision.explanation) box.appendChild(h('div', { class: 'policy-kv' }, h('b', { text: 'Explanation: ' }), h('span', { text: decision.explanation })));
    if (decision) {
      const flags = [];
      if (decision.needs_consent) flags.push('needs consent');
      if (decision.preview_required) flags.push('preview required');
      if (flags.length) box.appendChild(h('div', { class: 'policy-kv' }, h('b', { text: 'Guard: ' }), h('span', { text: flags.join(', ') })));
    }
  }

  const benchEv = benchmarkEvidenceView(pickBenchmarkEvidence());
  if (benchEv) {
    const label = t('gui.benchcost.label', null,
      'Measured benchmark evidence (not a settled invoice)');
    const section = h('div', { id: 'policyBenchmarkEvidence', class: 'note-box', role: 'status',
      style: 'margin:8px 0;overflow-wrap:anywhere' });
    section.appendChild(h('div', { style: 'font-weight:700;margin-bottom:4px', text: label }));
    section.appendChild(h('div', { class: 'policy-kv' },
      h('b', { text: t('gui.benchcost.policy_heading', null,
        'Measured benchmark efficiency evidence') })));
    if (benchEv.mult != null) {
      section.appendChild(h('div', { class: 'policy-kv' },
        h('span', { class: 'muted small-text',
          text: t('gui.benchcost.policy_multiplier', null, 'Effective cost multiplier') + ': ' }),
        h('b', { text: '\u00d7' + benchEv.mult.toFixed(2) })));
    }
    if (benchEv.simulated != null) {
      const kind = benchEv.simulated === true
        ? t('gui.benchcost.simulated', null, 'Simulated')
        : t('gui.benchcost.measured', null, 'Measured');
      section.appendChild(h('div', { class: 'policy-kv' },
        h('span', { class: 'muted small-text',
          text: t('gui.benchcost.policy_type', null, 'Evidence type') + ': ' }),
        h('span', { class: benchEv.simulated ? 'tag act' : 'tag ok', text: kind })));
    }
    if (benchEv.suite) {
      section.appendChild(h('div', { class: 'policy-kv' },
        h('span', { class: 'muted small-text',
          text: t('gui.benchcost.policy_suite', null, 'Workload suite') + ': ' }),
        h('span', { text: benchEv.suite })));
    }
    if (benchEv.measuredAt) {
      section.appendChild(h('div', { class: 'policy-kv' },
        h('span', { class: 'muted small-text',
          text: t('gui.benchcost.policy_measured_at', null, 'Measured at') + ': ' }),
        h('span', { text: benchEv.measuredAt })));
    }
    box.appendChild(section);
  }

  box.appendChild(h('div', { class: 'policy-subhead', text: 'Cost uncertainty' }));
  const uncertainty = (decision && decision.uncertainty) || [];
  if (!resolved) {
    box.appendChild(h('div', { class: 'policy-kv muted', text: 'No cost uncertainty computed: no policy mode is active.' }));
  } else if (!uncertainty.length) {
    box.appendChild(h('div', { class: 'policy-kv muted', text: 'No cost uncertainty reported by the resolver.' }));
  } else {
    const ul = h('ul', { class: 'policy-list' });
    uncertainty.forEach(function (u) { ul.appendChild(h('li', { text: String(u) })); });
    box.appendChild(ul);
  }

  box.appendChild(h('div', { class: 'policy-subhead', text: 'Stale recommendation' }));
  const staleCards = (resolved && resolved.stale_cards) || [];
  const recStale = !!(rec && rec.stale);
  if (!resolved && !rec) {
    box.appendChild(h('div', { class: 'policy-kv muted', text: 'No active policy; no stale recommendation to report.' }));
  } else if (staleCards.length || recStale) {
    const parts = [];
    if (recStale) parts.push('stale recommendation invalidated; settings withheld');
    staleCards.forEach(function (s) { parts.push(String(s)); });
    if (rec && rec.uncertainties && rec.uncertainties.length) {
      rec.uncertainties.forEach(function (u) { parts.push(String(u)); });
    }
    box.appendChild(h('div', { class: 'note-box', role: 'status', text: 'Stale recommendation: ' + parts.join('; ') }));
  } else {
    box.appendChild(h('div', { class: 'policy-kv muted', text: 'No stale recommendation: evidence is current.' }));
  }

  box.appendChild(h('div', { class: 'policy-subhead', text: 'Recommendation' }));
  if (!rec) {
    box.appendChild(h('div', { class: 'policy-kv muted', text: 'No recommendation available for this draft.' }));
  } else if (rec.error) {
    box.appendChild(h('div', { class: 'policy-kv', text: 'Recommendation unavailable: ' + rec.error }));
  } else {
    const conf = Number(rec.confidence || 0);
    box.appendChild(h('div', { class: 'policy-kv' },
      h('span', { text: 'Task: ' + String(rec.task_type || '') + ' · Mode: ' + String(rec.mode || '')
        + ' · Confidence: ' + conf.toFixed(2) + ' · Stale: ' + (rec.stale ? 'yes' : 'no') })));
    if (rec.reason) box.appendChild(h('div', { class: 'policy-kv muted small-text', text: String(rec.reason) }));
    const recUnc = Array.isArray(rec.uncertainties) ? rec.uncertainties : [];
    if (recUnc.length) {
      box.appendChild(h('div', { class: 'policy-kv', text: 'Recommendation uncertainty:' }));
      const ul = h('ul', { class: 'policy-list' });
      recUnc.forEach(function (u) { ul.appendChild(h('li', { text: String(u) })); });
      box.appendChild(ul);
    }
    const settings = rec.settings || {};
    const keys = Object.keys(settings);
    if (rec.stale) {
      box.appendChild(h('div', { class: 'policy-kv', text: 'Stale recommendation: settings are withheld until evidence is refreshed.' }));
    } else if (keys.length) {
      box.appendChild(h('div', { class: 'policy-kv mono small-text',
        text: 'Settings: ' + keys.sort().map(function (k) { return k + '=' + String(settings[k]); }).join(', ') }));
    }
  }
}

function paintOverrideState(box) {
  const ref = String((POLICY.draft && POLICY.draft.override) || '').trim();
  PDC.clear(box);
  if (!ref) {
    box.appendChild(h('span', { class: 'muted small-text', text: 'Manual override: none.' }));
    return;
  }
  let resolved = null;
  let reasons = [];
  if (POLICY.preview && POLICY.preview.resolved) {
    resolved = POLICY.preview.resolved;
    reasons = (resolved.decision && resolved.decision.reasons) || [];
  } else if (POLICY.data && POLICY.data.resolved
      && ref === String(POLICY.data.override || '').trim()) {
    resolved = POLICY.data.resolved;
    reasons = (resolved.decision && resolved.decision.reasons) || [];
  }
  let text;
  if (reasons.indexOf('manual_override') >= 0) {
    text = 'Manual override retained: ' + ref + '. Hard invariants still apply.';
  } else if (reasons.indexOf('override_route_not_found') >= 0 || reasons.indexOf('manual_override_refused') >= 0) {
    text = 'Manual override refused: ' + reasons.join(', ') + '.';
  } else if (resolved && resolved.decision && resolved.decision.allowed) {
    text = 'Manual override applied: ' + ref + '.';
  } else if (resolved) {
    text = 'Manual override state: ' + ref + ' (' + (reasons.join(', ') || 'not applied') + ').';
  } else {
    text = 'Manual override retained: ' + ref + ' (preview to verify).';
  }
  box.appendChild(h('span', { class: 'small-text', text: text }));
}

function paintConsentState(box) {
  const d = POLICY.draft || {};
  const provider = String(d.hybridConsentProvider || '').trim();
  const state = d.hybridRevoked ? 'revoked' : (d.hybridConsent ? 'granted' : 'missing');
  const saved = POLICY.data && POLICY.data.hybrid_consent_status
    ? ' (saved: ' + POLICY.data.hybrid_consent_status + ')' : '';
  PDC.clear(box);
  box.appendChild(h('span', { class: 'muted small-text',
    text: 'Consent destination: ' + (provider || '(unspecified)') + ' — state: ' + state + saved }));
}

export function policyPanel(ctx) {
  if (!POLICY.data && !POLICY.loading && !POLICY.error) loadPolicy(ctx, false);
  if (!POLICY.draft && !POLICY.data) {
    return h('div', { id: 'policyPreviewPanel', class: 'policy-preview' },
      h('div', { class: 'policy-head' }, h('b', { text: 'Model policy preview' })),
      h('div', { class: POLICY.error ? 'note-box err' : 'muted small-text', role: POLICY.error ? 'alert' : null,
        text: POLICY.error || 'Loading model policy…' }));
  }
  if (!POLICY.draft) POLICY.draft = draftFrom(POLICY.data);
  const draft = POLICY.draft;
  const data = POLICY.data || {};
  const modes = data.modes || {};
  const busy = POLICY.busy || POLICY.loading;
  const disabled = busy ? true : null;

  const panel = h('div', { id: 'policyPreviewPanel', class: 'policy-preview' });
  panel.appendChild(h('div', { class: 'policy-head' },
    h('b', { text: 'Model policy preview' }),
    h('span', { class: 'muted small-text',
      text: 'Preview all six modes, uncertainty and stale recommendations, then save, cancel or reload. Validation only: no model calls, no calibration.' })));

  if (POLICY.conflict) {
    const revNote = (POLICY.conflict.expectedRevision || POLICY.conflict.currentRevision)
      ? ' (' + String(POLICY.conflict.expectedRevision || '?').slice(0, 8)
        + ' → ' + String(POLICY.conflict.currentRevision || '?').slice(0, 8) + ')'
      : '';
    panel.appendChild(h('div', { id: 'policyConflictBanner', class: 'note-box err policy-conflict', role: 'alert' },
      h('div', { text: POLICY.conflict.detail + revNote }),
      h('div', { class: 'small-text', style: 'margin-top:4px',
        text: 'Another window saved newer settings. Press Reload policy to get the latest policy, then reapply your draft.' })));
  }
  if (POLICY.error && !POLICY.conflict) {
    panel.appendChild(h('div', { id: 'policyError', class: 'note-box err', role: 'alert', text: POLICY.error }));
  }

  panel.appendChild(h('div', { class: 'policy-subhead', text: 'Policy mode (six modes)' }));
  const modesBox = h('div', { class: 'policy-modes', role: 'radiogroup', 'aria-label': 'Model policy mode' });
  const cards = [];
  MODE_ORDER.forEach(function (mode) {
    const spec = modes[mode] || {};
    const id = 'policyMode-' + mode;
    const input = h('input', {
      type: 'radio', id: id, name: 'policyMode', value: mode,
      checked: draft.mode === mode,
    });
    const card = h('label', { class: 'policy-mode-card' + (draft.mode === mode ? ' on' : ''), for: id },
      input,
      h('span', { class: 'policy-mode-label', text: spec.label || MODE_LABELS[mode] }),
      h('span', { class: 'muted small-text', text: mode }));
    cards.push({ mode: mode, input: input, card: card });
    modesBox.appendChild(card);
  });
  panel.appendChild(modesBox);

  const detailBox = h('div', { id: 'policyModeDetail', class: 'policy-detail' });
  panel.appendChild(detailBox);

  const resultBox = h('div', { id: 'policyResult', class: 'policy-result' });
  panel.appendChild(resultBox);

  const pinWrap = h('div', { class: 'policy-field' },
    h('label', { for: 'policyPin', text: 'Fixed model pin (profile or endpoint|model) — required for Fixed model' }),
    h('input', {
      id: 'policyPin', type: 'text', class: 'mono', spellcheck: false,
      autocomplete: 'off', value: draft.pin,
      placeholder: 'e.g. local or http://127.0.0.1:11434/v1|model',
    }));

  const overrideWrap = h('div', { class: 'policy-field' },
    h('label', { for: 'policyOverride', text: 'Manual override (profile or model ref) — wins over mode ranking, never over hard invariants' }),
    h('input', {
      id: 'policyOverride', type: 'text', class: 'mono', spellcheck: false,
      autocomplete: 'off', value: draft.override, placeholder: 'e.g. default',
    }),
    h('div', { id: 'policyOverrideState', class: 'policy-kv' }));
  const overrideInput = overrideWrap.querySelector('input');
  const overrideState = overrideWrap.querySelector('#policyOverrideState');

  const rulesWrap = h('div', { class: 'policy-field' },
    h('label', { for: 'policyRules', text: 'Custom rules (ordered JSON list for Custom mode)' }),
    h('textarea', {
      id: 'policyRules', spellcheck: false, rows: '4',
      placeholder: '[{"name":"spend-cap","when":{"min_cumulative_spend_usd":1.0},"profile":"default"}]',
    }),
    h('div', { class: 'muted small-text',
      text: 'Each rule needs a when mapping; the last satisfied rule wins. Used only in Custom mode; invalid JSON is rejected before save.' }));
  const rulesInput = rulesWrap.querySelector('textarea');
  rulesInput.value = draft.rulesText;

  const consentWrap = h('div', { class: 'policy-field' },
    h('span', { class: 'policy-subhead', style: 'display:block', text: 'Hybrid consent & revoke destination' }),
    h('label', { class: 'chk' },
      h('input', { id: 'policyHybridConsent', type: 'checkbox', checked: draft.hybridConsent }),
      ' Hybrid consent granted (hosted rescue still needs a preview and approval)'),
    h('div', { class: 'policy-field', style: 'margin:4px 0' },
      h('label', { for: 'policyHybridProvider', text: 'Consent provider / destination' }),
      h('input', {
        id: 'policyHybridProvider', type: 'text', class: 'mono', spellcheck: false,
        autocomplete: 'off', value: draft.hybridConsentProvider,
        placeholder: 'provider or destination label (blank = any)',
      })),
    h('label', { class: 'chk' },
      h('input', { id: 'policyHybridRevoked', type: 'checkbox', checked: draft.hybridRevoked }),
      ' Consent revoked (blocks hosted rescue)'),
    h('div', { id: 'policyConsentState', class: 'policy-kv' }));
  const consentState = consentWrap.querySelector('#policyConsentState');

  panel.appendChild(pinWrap);
  panel.appendChild(overrideWrap);
  panel.appendChild(rulesWrap);
  panel.appendChild(consentWrap);

  const statusEl = h('span', { id: 'policyStatus', class: 'policy-status muted small-text', role: 'status', 'aria-live': 'polite' });
  const previewBtn = h('button', {
    id: 'policyPreviewBtn', type: 'button', class: 'small',
    text: POLICY.busy && POLICY.busyAction === 'preview' ? 'Previewing…' : 'Preview policy',
    disabled: disabled,
  });
  const saveBtn = h('button', {
    id: 'policySaveBtn', type: 'button', class: 'primary',
    text: POLICY.busy && POLICY.busyAction === 'save' ? 'Saving…' : 'Save policy',
    disabled: disabled || !isDirty(),
  });
  const cancelBtn = h('button', {
    id: 'policyCancelBtn', type: 'button', class: 'small',
    text: 'Cancel',
    disabled: disabled || !isDirty(),
  });
  const reloadBtn = h('button', {
    id: 'policyReloadBtn', type: 'button', class: 'small',
    text: 'Reload policy',
    disabled: disabled,
  });
  const revokeBtn = h('button', {
    id: 'policyRevokeBtn', type: 'button', class: 'small danger',
    text: POLICY.busy && POLICY.busyAction === 'revoke' ? 'Revoking…' : 'Revoke destination',
    disabled: disabled,
  });

  const actions = h('div', { class: 'policy-actions' },
    previewBtn, saveBtn, cancelBtn, reloadBtn, revokeBtn, statusEl);
  panel.appendChild(actions);

  function updateStatusAndButtons() {
    const dirty = isDirty();
    if (saveBtn) saveBtn.disabled = !!busy || !dirty;
    if (cancelBtn) cancelBtn.disabled = !!busy || !dirty;
    if (previewBtn) previewBtn.disabled = !!busy;
    if (reloadBtn) reloadBtn.disabled = !!busy;
    if (revokeBtn) revokeBtn.disabled = !!busy;
    let msg = '';
    if (POLICY.conflict) msg = POLICY.conflict.detail;
    else if (POLICY.error) msg = POLICY.error;
    else if (POLICY.busy) {
      msg = POLICY.busyAction === 'preview' ? 'Previewing draft…'
        : POLICY.busyAction === 'revoke' ? 'Revoking destination…'
          : 'Saving draft…';
    } else if (POLICY.loading) msg = 'Loading model policy…';
    else if (POLICY.message) msg = POLICY.message;
    else if (dirty) msg = 'Unsaved changes.';
    else if (POLICY.data && POLICY.data.mode) msg = 'Saved policy: ' + String(POLICY.data.mode) + '.';
    else msg = t('settings.policy.explicit_profile_note', null, 'Explicit profile (default — uses the model you pick). Policy modes below are optional automatic routing tools.');
    statusEl.textContent = msg;
    statusEl.className = 'policy-status small-text ' + (
      POLICY.conflict || POLICY.error ? 'policy-bad'
        : (dirty ? 'muted' : 'muted'));
  }

  function markDirtyLocal() {
    POLICY.preview = null;
    POLICY.message = '';
    if (POLICY.conflict) POLICY.conflict = null;
    if (POLICY.error) POLICY.error = '';
    paintModeDetail(detailBox, draft.mode);
    paintResult(resultBox);
    paintOverrideState(overrideState);
    paintConsentState(consentState);
    updateStatusAndButtons();
  }

  panel.addEventListener('input', function (ev) {
    const target = ev.target;
    if (!target) return;
    if (target.id === 'policyPin') draft.pin = target.value;
    else if (target.id === 'policyOverride') draft.override = target.value;
    else if (target.id === 'policyRules') draft.rulesText = target.value;
    else if (target.id === 'policyHybridProvider') draft.hybridConsentProvider = target.value;
    else return;
    markDirtyLocal();
  });
  panel.addEventListener('change', function (ev) {
    const target = ev.target;
    if (!target) return;
    if (target.name === 'policyMode') {
      draft.mode = target.value;
      cards.forEach(function (item) {
        item.card.classList.toggle('on', item.input.checked);
      });
      markDirtyLocal();
    } else if (target.id === 'policyHybridConsent') {
      draft.hybridConsent = !!target.checked;
      markDirtyLocal();
    } else if (target.id === 'policyHybridRevoked') {
      draft.hybridRevoked = !!target.checked;
      markDirtyLocal();
    }
  });

  previewBtn.addEventListener('click', function () { previewPolicy(ctx); });
  saveBtn.addEventListener('click', function () { savePolicy(ctx); });
  cancelBtn.addEventListener('click', function () { cancelPolicy(ctx); });
  reloadBtn.addEventListener('click', function () { loadPolicy(ctx, true, 'policyReloadBtn'); });
  revokeBtn.addEventListener('click', function () { revokeDestination(ctx); });

  paintModeDetail(detailBox, draft.mode);
  paintResult(resultBox);
  paintOverrideState(overrideState);
  paintConsentState(consentState);
  updateStatusAndButtons();

  return panel;
}

export { resetPolicy };
