// pedacito gui view -- Hosted providers, model discovery/calibration,
// credentials, auto-tune, optional extras & first-run wizard (extracted from settings.js).
import { PDC } from '../app.js';

const t = (key, vars, fb) => (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
const h = (...args) => PDC.h(...args);

// Thinking-level choice labels shared by the settings select builders.
const THINKING_FALLBACKS = {
  default: 'Default', off: 'Off', on: 'On',
  low: 'Low', medium: 'Medium', high: 'High', xhigh: 'xHigh'
};
function thinkingLabel(c) {
  const k = String(c || '').trim().toLowerCase();
  return t('gui.thinking.level.' + k, null, THINKING_FALLBACKS[k] || c);
}

// WP-9801: the Settings -> Profiles execution-loop override select. Plain
// mode labels, a rationale tooltip per option and the __inherit__ option for
// profile semantics; `auto` keeps the deterministic loop selector, a named
// loop is an explicit manual override that wins over auto.
function executionModeControl(item, value, onchange, inheritLabel, hint) {
  const loopValues = ['auto', 'two_phase', 'interleaved', 'direct',
                      'micro_step', 'deep_refactor'];
  const loopFallbacks = { auto: 'Auto (recommended)', two_phase: 'Two-Phase',
                          interleaved: 'Interleaved', direct: 'Direct',
                          micro_step: 'Micro-Step',
                          deep_refactor: 'Deep Refactor' };
  const loopOpts = loopValues.map((c) => h('option', {
    value: c,
    title: t('gui.loop.mode_tip.' + c, null, ''),
    text: t('gui.loop.mode.' + c, null, loopFallbacks[c]),
  }));
  if (inheritLabel) {
    loopOpts.unshift(h('option', { value: '__inherit__', text: inheritLabel }));
  }
  const el = h('select', {
    title: hint || t('gui.settings.execution_mode_hint', null,
      'Execution loop for this profile: Auto picks deterministically from '
      + 'the measured model, context and task; a named loop is an explicit '
      + 'override that wins over Auto.'),
  }, loopOpts);
  el.value = (value === undefined || value === null || value === '')
    ? (inheritLabel ? '__inherit__' : 'auto') : String(value);
  el.addEventListener('change', () => onchange(el.value === '__inherit__' ? null : el.value));
  return el;
}

// Model discovery state survives tab switches.
const SCAN = {
  busy: false, rows: [], err: '', custom: '', vram: '',
  pick: {}, name: {}, def: '', importing: false,
  defaultProfile: '', keepDefault: false,
  collapsed: false, collapsedGroups: {}, apiKey: {},
};

// Auto-Tune wizard state.
const TUNE = {
  hardware: 'hosted', model: 'medium', codebase: 'medium',
  priority: 'balanced', dual_gpu: 'none',
  result: null, err: '', busy: false,
};

// Named credential slots (API Keys tab).
const CRED = {
  data: null, loaded: false, loading: false, err: '',
  test: {}, testing: {}, busy: false,
  form: { id: '', provider: '', label: '', billing: 'payg',
          secret: '', env: '', store: 'keyring' },
};

// Hosted-provider catalog + connect/import dialog state.
const CLOUD = {
  presets: [],
  fetched: false,
};
const HC = {
  preset: '', base: '', key: '', env: '', busy: false,
  refreshing: false, probed: false, verified: false, err: '',
  models: [], pick: {}, name: {}, def: '', search: '',
  defaultProfile: '', keepDefault: false, rescanProfile: '',
  importing: false, modal: null, body: null,
};

function _presets() {
  if (!CLOUD.presets.length && Array.isArray(PDC.FALLBACK_PROVIDER_CATALOG)) {
    CLOUD.presets = PDC.FALLBACK_PROVIDER_CATALOG.slice();
  }
  return CLOUD.presets;
}

// First-run wizard state.
const WIZ = { tab: 'local', hwMem: undefined, hwLoaded: false, hwWaiters: null };
function ensureWizardHardware(onMemory) {
  if (WIZ.hwLoaded) { onMemory(WIZ.hwMem || null); return; }
  if (WIZ.hwWaiters) { WIZ.hwWaiters.push(onMemory); return; }
  WIZ.hwWaiters = [onMemory];
  PDC.api('/api/hardware').then((j) => {
    const mem = (j && (j.memory || j.hardware)) || null;
    WIZ.hwMem = mem;
    WIZ.hwLoaded = true;
    if (mem && PDC.setMemory) PDC.setMemory(mem);
    const waiters = WIZ.hwWaiters || [];
    WIZ.hwWaiters = null;
    waiters.forEach((fn) => { try { fn(mem); } catch (e) {} });
  }, () => {
    WIZ.hwLoaded = true;
    WIZ.hwMem = null;
    const waiters = WIZ.hwWaiters || [];
    WIZ.hwWaiters = null;
    waiters.forEach((fn) => { try { fn(null); } catch (e) {} });
  });
}
const WHZ = {
  preset: '', base: '', model: '', key: '', env: '', busy: false,
  err: '', tested: false, ok: false,
};

// ----- first-run wizard ------------------------------------------------------
function modelError(value, offered = []) {
  const id = value.trim();
  if (!id || /^(model-id|model id|\?|https?:\/\/.*)$/i.test(id) || /[\x00-\x1f\x7f]/.test(id)) {
    return 'Enter the model ID as reported by the server.';
  }
  if (offered.length && !offered.includes(id)) {
    return 'This model ID was not reported by this server. Replace the entire ID or test the server again.';
  }
  return '';
}

function modelField(input, ...extras) {
  input.addEventListener('focus', () => input.select());
  const replace = h('button', {
    type: 'button', class: 'small', text: 'Replace model',
    onclick: () => { input.focus(); input.select(); },
  });
  return h('div', { class: 'row' }, input, ...extras, replace);
}

function wizardLocal(ctx) {
  const url = h('input', { type: 'text', value: 'http://localhost:1234/v1', class: 'grow' });
  const model = h('input', { type: 'text', value: '', class: 'grow', list: 'modelOptions', placeholder: 'model id as the server reports it' });
  const detectedVram = _localGpuVramGb();
  const vram = h('input', {
    id: 'wizardVram',
    type: 'number',
    min: '1',
    step: '1',
    required: true,
    value: detectedVram ? String(detectedVram) : '',
    placeholder: detectedVram ? (detectedVram + ' GB (auto-detected)') : 'GB of GPU VRAM (required, e.g. 8)',
  });
  ensureWizardHardware((mem) => {
    const gb = _vramGbFromMemory(mem);
    if (gb >= 1 && !String(vram.value || '').trim()) {
      vram.value = String(gb);
      vram.placeholder = gb + ' GB (auto-detected)';
    }
  });
  const list = h('datalist', { id: 'modelOptions' });
  const found = h('div', { class: 'row', style: 'margin-top:6px' });
  const status = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
  let saving = false;
  let probeId = 0, offered = [], prefill = '';
  function setModels(models) {
    offered = models;
    PDC.clear(list);
    models.forEach((m) => list.appendChild(h('option', { value: m })));
    if (!model.value || model.value === prefill) {
      prefill = models[0] || '';
      model.value = prefill;
    }
    status.className = 'muted small-text';
    status.textContent = models.length
      ? 'Server reports ' + models.length + ' model(s): ' + models.slice(0, 6).join(', ')
        + '. Check the model ID or replace it before saving.'
      : '';
  }
  url.addEventListener('input', () => { probeId++; setModels([]); });
  function probe() {
    const id = ++probeId;
    setModels([]);
    status.className = 'muted small-text';
    status.textContent = 'Testing\u2026';
    PDC.api('/api/settings/models', { base_url: url.value, api_key: '' }).then((j) => {
      if (id !== probeId) return;
      if (!j || !j.ok) {
        status.style.whiteSpace = 'pre-wrap';
        status.textContent = '\u2717 ' + ((j && j.error) || 'probe failed');
        return;
      }
      setModels(j.models || []);
      if (!offered.length) status.textContent = 'Reachable, but no models were reported.';
    }).catch(() => {
      if (id !== probeId) return;
      status.className = 'note-box err';
      status.textContent = '\u2717 Could not reach the GUI server.';
    });
  }
  function discover() {
    PDC.clear(found);
    found.appendChild(h('span', { class: 'muted small-text', text: 'Looking for LM Studio and Ollama\u2026' }));
    PDC.api('/api/settings/discover', {}).then((j) => {
      PDC.clear(found);
      if (!j || !j.servers || !j.servers.length) {
        found.appendChild(h('span', { class: 'muted small-text', text: 'No local server found; enter its URL.' }));
        return;
      }
      j.servers.forEach((s) => {
        found.appendChild(h('button', {
          class: 'small',
          text: s.label + ' (' + s.models.length + ')',
          onclick: () => {
            probeId++;
            url.value = s.base_url;
            setModels(s.models);
          },
        }));
      });
    }).catch(() => {
      PDC.clear(found);
      found.appendChild(h('span', { class: 'muted small-text', text: 'Could not search local servers.' }));
    });
  }
  const createBtn = h('button', {
    class: 'primary',
    text: ctx.createConfigLabel(),
    title: ctx.createConfigTitle(),
    onclick: () => {
      if (saving) return;
      const u = String(url.value || '').trim();
      const m = String(model.value || '').trim();
      const rawVram = String(vram.value || '').trim();
      const vramNum = Number(rawVram);
      const error = modelError(m, offered);
      if (!/^https?:\/\/[^/\s]+/i.test(u) || error) {
        status.className = 'note-box err';
        status.textContent = error || 'Enter an HTTP or HTTPS server URL.';
        (error ? model : url).focus();
        return;
      }
      if (!rawVram || !Number.isInteger(vramNum) || vramNum < 1) {
        status.className = 'note-box err';
        status.textContent = PDC.lang === 'es'
          ? 'Indica vram_gb en GB enteros (p. ej. 8, 12, 24) para ajustar el contexto local.'
          : 'Enter vram_gb as whole gigabytes (e.g. 8, 12, 24) so local context sizing works.';
        vram.focus();
        return;
      }
      status.className = 'muted small-text';
      status.textContent = '';
      saving = true;
      createBtn.disabled = true;
      Promise.resolve(ctx.save({ base_url: u, model: m, vram_gb: vramNum }, '/api/settings/setup', 'Config created.'))
        .catch(() => {})
        .finally(() => { saving = false; createBtn.disabled = false; });
    },
  });
  return h('div', { class: 'form' },
    h('label', { text: 'Server URL' }), h('div', { class: 'row' }, url, h('button', { text: 'Test', onclick: probe }), h('button', { text: 'Find servers', onclick: discover })),
    h('label', { text: '' }), found,
    h('label', { text: 'Model' }), modelField(model, list),
    h('label', { text: 'vram_gb' }), vram,
    status,
    h('div', { class: 'row', style: 'margin-top:12px' }, createBtn));
}

function whzPreset() {
  const ps = _presets();
  for (let i = 0; i < ps.length; i++) if (ps[i].id === WHZ.preset) return ps[i];
  return null;
}

function whzApply() {
  const p = whzPreset();
  WHZ.key = '';
  WHZ.model = '';
  WHZ.base = p ? p.base_url : '';
  WHZ.env = p ? p.api_key_env : '';
  WHZ.err = ''; WHZ.tested = false; WHZ.ok = false;
}

function whzSeed() {
  if (WHZ.preset) return;
  loadPresets();
  const p = _presets()[0];
  WHZ.preset = p ? p.id : 'custom';
  whzApply();
}

function whzTest(ctx) {
  if (WHZ.busy) return;
  WHZ.busy = true; WHZ.err = ''; WHZ.tested = false; WHZ.ok = false; ctx.render();
  PDC.api('/api/providers/probe', {
    preset_id: WHZ.preset, base_url: WHZ.base, api_key: WHZ.key,
    api_key_env: WHZ.env, file: 'user',
  }).then((j) => {
    WHZ.tested = true;
    WHZ.ok = !!(j && j.ok);
    WHZ.err = WHZ.ok ? '' : (j && (j.error || j.detail)) || 'the provider rejected the key';
  }).catch(() => {
    WHZ.tested = true;
    WHZ.ok = false;
    WHZ.err = 'The GUI server did not answer.';
  }).finally(() => {
    WHZ.busy = false;
    ctx.render();
  });
}

function whzCreate(ctx) {
  if (WHZ.busy) return;
  const baseUrl = String(WHZ.base || '').trim();
  const model = String(WHZ.model || '').trim();
  const error = modelError(model);
  if (!baseUrl || error) {
    WHZ.err = error || 'Enter the provider base URL.';
    ctx.render();
    return;
  }
  const key = String(WHZ.key || '').trim();
  const env = key ? '' : String(WHZ.env || '').trim();
  const credId = (WHZ.preset === 'custom' ? 'custom' : WHZ.preset) + ':first_run';
  const payload = {
    preset_id: WHZ.preset,
    base_url: baseUrl,
    model,
    provider: (whzPreset() || {}).provider || '',
    api_key_env: env,
    api_key: key,
    credential_id: key ? credId : '',
    verify: !!key,
  };
  WHZ.busy = true; WHZ.err = ''; ctx.render();
  PDC.api('/api/settings/setup-hosted', payload).then((j) => {
    if (!j || !j.ok) {
      WHZ.tested = !!key;
      WHZ.ok = false;
      WHZ.err = (j && (j.detail || j.error)) || 'could not create the config';
      return;
    }
    WHZ.key = '';
    WHZ.err = '';
    ctx.applySavedData(j);
    PDC.toast('Hosted provider configured.');
    PDC.refreshState();
  }).catch((e) => {
    WHZ.err = (e && e.message) || 'could not create the config';
  }).finally(() => {
    WHZ.busy = false;
    ctx.render();
  });
}

function wizardHosted(ctx) {
  whzSeed();
  const ps = _presets();
  const psel = h('select', {}, ps.map((x) => h('option', { value: x.id, text: x.label }))
    .concat([h('option', { value: 'custom', text: 'Custom OpenAI-Compatible\u2026' })]));
  psel.value = WHZ.preset;
  psel.addEventListener('change', () => { WHZ.preset = psel.value; whzApply(); ctx.render(); });
  const bIn = h('input', {
    type: 'text', class: 'mono', value: WHZ.base, autocomplete: 'off',
    spellcheck: false, placeholder: 'https://api.provider.com/v1',
  });
  bIn.addEventListener('input', () => { WHZ.base = bIn.value; });
  const mIn = h('input', {
    type: 'text', class: 'mono', value: WHZ.model, autocomplete: 'off',
    spellcheck: false, placeholder: 'model id',
  });
  mIn.addEventListener('input', () => { WHZ.model = mIn.value.trim(); });
  const kIn = h('input', {
    type: 'password', class: 'mono', value: WHZ.key, autocomplete: 'off',
    placeholder: 'paste the API key \u2014 or leave blank to read it from the env var',
  });
  kIn.addEventListener('input', () => { WHZ.key = kIn.value; });
  const eIn = h('input', {
    type: 'text', class: 'mono', value: WHZ.env, autocomplete: 'off',
    placeholder: 'env var holding the key, e.g. DEEPSEEK_API_KEY',
  });
  eIn.addEventListener('input', () => { WHZ.env = eIn.value.trim(); });
  const hasErr = !!(WHZ.err || (WHZ.tested && !WHZ.ok));
  const status = h('div', {
    class: hasErr ? 'note-box err' : 'muted small-text',
    style: 'margin-top:6px',
  });
  if (WHZ.err) {
    status.textContent = '\u2717 ' + WHZ.err;
  } else if (WHZ.tested) {
    status.textContent = WHZ.ok ? '\u2713 Connected \u2014 the key works.' : '\u2717 the provider rejected the key';
  }
  return h('div', { class: 'form' },
    h('label', { text: 'Provider' }), psel,
    h('label', { text: 'Base URL' }), bIn,
    h('label', { text: 'Model' }), modelField(mIn),
    h('label', { text: 'API key' }), kIn,
    h('label', { text: 'or env var' }), eIn,
    status,
    h('div', { class: 'row', style: 'margin-top:12px' },
      h('button', { text: WHZ.busy ? 'Testing\u2026' : 'Test connection', disabled: WHZ.busy, onclick: () => whzTest(ctx) }),
      h('button', {
        class: 'primary',
        text: WHZ.busy ? 'Saving\u2026' : ctx.createConfigLabel(),
        title: ctx.createConfigTitle(),
        disabled: WHZ.busy,
        onclick: () => whzCreate(ctx),
      })));
}

function wizard(ctx) {
  const box = h('div', {});
  const tabs = h('div', { class: 'stabs' });
  [['local', t('settings.wizard.local', null, 'Local Model Server')],
   ['hosted', t('settings.wizard.hosted', null, 'Hosted API Provider')]].forEach((tb) => {
    tabs.appendChild(h('button', {
      class: WIZ.tab === tb[0] ? 'on' : '',
      text: tb[1],
      onclick: () => { WIZ.tab = tb[0]; ctx.render(); },
    }));
  });
  box.appendChild(tabs);
  box.appendChild(h('div', {
    class: 'note-box',
    text: t('settings.wizard.intro', null, 'No config file yet \u2014 pedacito is running on built-in defaults. Pick how your model is served; everything else has a working default.'),
  }));
  box.appendChild(WIZ.tab === 'local' ? wizardLocal(ctx) : wizardHosted(ctx));
  return box;
}

// ----- URL / name normalization + hosted provider helpers --------------------
function normUrl(u) {
  u = String(u || '').trim().replace(/\/+$/, '');
  u = u.replace(/^([a-zA-Z][a-zA-Z0-9+.\-]*:\/\/)localhost(?=[:/]|$)/i, '$1127.0.0.1');
  const auth = u.match(/^([a-zA-Z][a-zA-Z0-9+.\-]*:\/\/[^/]*)([\s\S]*)$/);
  if (auth) u = auth[1].toLowerCase() + auth[2];
  const sfx = u.match(/(\/api\/v1|\/v1)$/);
  if (sfx) u = u.slice(0, -sfx[0].length).replace(/\/+$/, '');
  return u;
}

function sanitizeName(s) {
  s = String(s || '').trim().toLowerCase().replace(/[^a-z0-9_\-\/]+/g, '_');
  s = s.replace(/([-_]){2,}/g, '$1');
  s = s.replace(/^[-_]+|[-_]+$/g, '');
  while (s.length > 4 && /[-_]gguf$/.test(s)) s = s.replace(/[-_]gguf$/, '').replace(/^[-_]+|[-_]+$/g, '');
  if (s.length > 32) s = s.slice(0, 32).replace(/[-_]+$/, '');
  return s;
}

function hcPreset() {
  const ps = _presets();
  for (let i = 0; i < ps.length; i++) if (ps[i].id === HC.preset) return ps[i];
  return null;
}

function hcApplyPreset() {
  const p = hcPreset();
  HC.key = '';
  HC.err = ''; HC.probed = false; HC.verified = false; HC.models = [];
  HC.pick = {}; HC.name = {}; HC.def = ''; HC.search = '';
  HC.defaultProfile = ''; HC.keepDefault = false; HC.rescanProfile = '';
  HC.base = p ? p.base_url : '';
  HC.env = p ? p.api_key_env : '';
}

function hcSeed() {
  if (HC.preset) return;
  const p = _presets()[0];
  HC.preset = p ? p.id : 'custom';
  hcApplyPreset();
}

function loadPresets() {
  if (CLOUD.fetched) return;
  CLOUD.fetched = true;
  PDC.api('/api/providers/presets').then((j) => {
    const list = Array.isArray(j) ? j : ((j && (j.presets || j.providers)) || []);
    if (!list.length) return;
    CLOUD.presets = list;
  }, () => {});
}

function hcVisible() {
  const flt = String(HC.search || '').trim().toLowerCase();
  return HC.models.filter((m) => !flt || String(m.id).toLowerCase().indexOf(flt) >= 0);
}

function hcPicked() {
  return HC.models.filter((m) => HC.pick[m.id] && !m.already_imported);
}

function hcSetPicks(on, hcRenderRows) {
  hcVisible().forEach((m) => { if (!m.already_imported) HC.pick[m.id] = on; });
  if (HC.def && !HC.pick[HC.def]) HC.def = '';
  if (on && !HC.def && !HC.keepDefault) {
    const first = hcPicked()[0]; if (first) HC.def = first.id;
  }
  hcRenderRows();
}

function hcProbe(hcRender) {
  if (HC.busy) return;
  const rescan = !!HC.rescanProfile;
  if (!rescan && !String(HC.base || '').trim()) {
    HC.err = 'Give the provider base URL first.'; hcRender(); return;
  }
  HC.busy = true; HC.err = ''; hcRender();
  const url = rescan ? '/api/providers/rescan' : '/api/providers/probe';
  const payload = rescan
    ? { profile: HC.rescanProfile, file: 'user' }
    : { preset_id: HC.preset, base_url: String(HC.base).trim(),
        api_key: HC.key, api_key_env: HC.env, file: 'user' };
  PDC.api(url, payload).then((j) => {
    if (!j) {
      HC.err = 'The GUI server did not answer.'; return;
    }
    if (j._status === 400 || (!j.ok && !Array.isArray(j.models))) {
      HC.err = j.detail || j.error || 'the GUI server refused the probe'; return;
    }
    HC.probed = true;
    HC.verified = !!j.ok;
    HC.err = j.ok ? '' : (j.error || j.detail || 'the provider rejected the key');
    HB_MERGE(j);
    HC.models = (j.models || []).map((m) => {
      if (typeof m === 'string') {
        return { id: m, suggested_profile_name: sanitizeName(m.split('/').pop()) };
      }
      return m;
    });
    HC.pick = {}; HC.name = {}; HC.def = '';
    HC.models.forEach((m) => {
      HC.pick[m.id] = !m.already_imported;
      HC.name[m.id] = m.suggested_profile_name || sanitizeName(String(m.id).split('/').pop());
    });
    if (!HC.keepDefault) {
      const first = hcPicked()[0];
      if (first) HC.def = first.id;
    }
  }).catch(() => {
    HC.err = 'The GUI server did not answer.';
  }).finally(() => {
    HC.busy = false;
    hcRender();
  });
}

function HB_MERGE(j) {
  if (j.base_url) HC.base = j.base_url;
  if (j.profile) HC.rescanProfile = j.profile;
  if (j.provider || j.preset) HC.preset = j.provider || j.preset;
  HC.defaultProfile = j.default_profile || '';
  HC.keepDefault = !!j.keep_default;
}

function buildHcRender(ctx) {
  if (!HC.body) return;
  const box = PDC.clear(HC.body);
  HC.rows = null;
  if (HC.rescanProfile) {
    box.appendChild(h('div', { class: 'form hp-form' },
      h('div', {
        class: 'note-box small-text',
        text: t('settings.hosted.rescan_reuse', null,
          'Reusing the saved base URL and credential for this profile \u2014 no key re-entry needed.'),
      }),
      h('div', { class: 'muted small-text mono', text: (HC.preset ? HC.preset + ' \u00b7 ' : '') + (HC.base || HC.rescanProfile) })));
  } else {
    const psel = h('select', {}, _presets().map((x) => h('option', { value: x.id, text: x.label }))
      .concat([h('option', { value: 'custom', text: 'Custom OpenAI-Compatible\u2026' })]));
    psel.value = HC.preset;
    psel.addEventListener('change', () => { HC.preset = psel.value; hcApplyPreset(); ctx.hcRender(); });
    const bIn = h('input', {
      type: 'text', class: 'mono', value: HC.base, autocomplete: 'off',
      spellcheck: false, placeholder: 'https://api.provider.com/v1',
    });
    bIn.addEventListener('input', () => { HC.base = bIn.value; });
    const kIn = h('input', {
      type: 'password', class: 'mono', value: HC.key, autocomplete: 'off',
      placeholder: 'paste the API key \u2014 or leave blank to read it from the env var',
    });
    kIn.addEventListener('input', () => { HC.key = kIn.value; });
    const eIn = h('input', {
      type: 'text', class: 'mono', value: HC.env, autocomplete: 'off',
      placeholder: 'env var holding the key, e.g. DEEPSEEK_API_KEY',
    });
    eIn.addEventListener('input', () => { HC.env = eIn.value.trim(); });
    box.appendChild(h('div', { class: 'form hp-form' },
      h('label', { text: 'Provider' }), psel,
      h('label', { text: 'Base URL' }), bIn,
      h('label', { text: 'API key' }), kIn,
      h('label', { text: 'or env var' }), eIn));
  }
  box.appendChild(h('div', { class: 'hp-foot' },
    h('button', {
      class: 'primary',
      text: HC.busy ? (HC.rescanProfile ? 'Rescanning\u2026' : 'Connecting\u2026')
        : (HC.rescanProfile ? t('settings.hosted.rescan_button', null, 'Rescan') : 'Connect & Fetch Models'),
      disabled: HC.busy,
      onclick: () => hcProbe(ctx.hcRender),
    }),
    h('button', {
      class: 'small ghost',
      text: HC.refreshing ? t('settings.hosted.refreshing', null, 'Refreshing\u2026') : t('settings.hosted.refresh_catalog', null, 'Refresh catalog'),
      title: t('settings.hosted.refresh_catalog_title', null, 'Refresh cached context-window and pricing metadata from models.dev'),
      disabled: HC.refreshing,
      onclick: ctx.hcRefreshCatalog,
    }),
    h('span', {
      class: 'muted small-text grow',
      text: HC.probed ? 'live model list from ' + HC.base.trim()
        : 'one GET to <base URL>/models (8s timeout) \u2014 nothing is written yet',
    })));
  if (HC.err) {
    box.appendChild(h('div', {
      class: 'note-box err',
      text: HC.err + (HC.probed ? ' \u2014 the key could not be verified; the curated list below stays importable.' : ''),
    }));
  }
  if (HC.verified) {
    box.appendChild(h('div', { class: 'hp-badge ok', text: '\u2713 Connected \u2014 ' + HC.models.length + ' model(s) available' }));
  }
  if (HC.busy) { box.appendChild(h('div', { class: 'tip', text: 'Asking the provider what it has\u2026' })); return box; }
  if (!HC.probed) return box;
  if (!HC.models.length) {
    box.appendChild(h('div', { class: 'tip', text: 'That server reported no chat models.' }));
    return box;
  }
  const search = h('input', {
    type: 'text', class: 'grow hp-search', value: HC.search,
    placeholder: 'filter models\u2026', spellcheck: false, autocomplete: 'off',
  });
  search.addEventListener('input', () => { HC.search = search.value; ctx.hcRenderRows(); });
  const keepRd = h('input', {
    type: 'radio', name: 'hcdefault', checked: HC.def === '',
    onchange: () => { HC.def = ''; ctx.hcRenderRows(); },
  });
  box.appendChild(h('div', { class: 'hp-tools' },
    h('label', { class: 'chk', title: t('settings.hosted.keep_default_title', null, 'Leave the existing default_profile unchanged when importing') },
      keepRd, ' ', t('settings.import.keep_default', null, 'Keep current default (do not change)')
        + (HC.defaultProfile ? ' \u2014 ' + HC.defaultProfile : '')),
    h('span', { class: 'grow' }),
    search,
    h('button', { class: 'small ghost', text: 'Select All', onclick: () => hcSetPicks(true, ctx.hcRenderRows) }),
    h('button', { class: 'small ghost', text: 'Unselect All', onclick: () => hcSetPicks(false, ctx.hcRenderRows) }),
    h('span', { class: 'muted small-text', text: 'embedding / speech / moderation models are filtered out' })));
  HC.rows = h('div', {});
  box.appendChild(HC.rows);
  ctx.hcRenderRows();
  return box;
}

function openHostedDialog(hcRender) {
  loadPresets();
  HC.rescanProfile = '';
  hcSeed();
  HC.key = '';
  HC.body = h('div', { class: 'hp-wrap' });
  HC.modal = PDC.modal(t('settings.hosted.title', null, 'Add Hosted Provider'), HC.body, [{ label: 'Close' }], { wide: true });
  hcRender();
  const f = HC.modal.box && HC.modal.box.querySelector('.hp-search');
  if (f) f.focus();
}

function importKeepDefaultControl(name, checked, defaultProfile, onChange) {
  return h('label', {
    class: 'chk',
    title: t('settings.scan.keep_default_title', null, 'Leave the existing default_profile unchanged when importing'),
  },
    h('input', { type: 'radio', name: name, checked: !!checked, onchange: onChange }),
    ' ',
    t('settings.import.keep_default', null, 'Keep current default (do not change)')
      + (defaultProfile ? ' \u2014 ' + defaultProfile : ''));
}

function hostedRescanButton(profileName, hcRender) {
  return h('button', {
    class: 'small',
    text: t('settings.provider.rescan', null, 'Rescan & add models'),
    title: t('settings.provider.rescan_title', null, 'Reuse the saved credential and base URL to add more models from this hosted provider'),
    onclick: function () { openHostedRescan(profileName, hcRender); },
  });
}

function hcImportBody(list) {
  return {
    preset_id: HC.rescanProfile ? '' : HC.preset,
    base_url: String(HC.base).trim(),
    api_key: HC.rescanProfile ? '' : HC.key,
    api_key_env: HC.rescanProfile ? '' : HC.env,
    reuse_profile: HC.rescanProfile || '',
    file: 'user',
    models: list,
  };
}

function openHostedRescan(profileName, hcRender) {
  loadPresets();
  HC.rescanProfile = profileName;
  HC.preset = ''; HC.base = ''; HC.key = ''; HC.env = '';
  HC.err = ''; HC.probed = false; HC.verified = false;
  HC.models = []; HC.pick = {}; HC.name = {}; HC.def = ''; HC.search = '';
  HC.defaultProfile = ''; HC.keepDefault = false;
  HC.body = h('div', { class: 'hp-wrap' });
  HC.modal = PDC.modal(t('settings.hosted.rescan_title', null, 'Rescan & Add Models'), HC.body, [{ label: 'Close' }], { wide: true });
  hcRender();
  hcProbe(hcRender);
}

// ----- scanner & calibration helpers -----------------------------------------
function rowKey(r) { return normUrl(r.server_url) + '::' + r.model_id; }
function pickedRows() { return SCAN.rows.filter((r) => SCAN.pick[rowKey(r)]); }
function groupRows(skey) { return SCAN.rows.filter((r) => normUrl(r.server_url) === skey); }

function setPicks(rows, on, render) {
  rows.forEach((r) => { if (!r.already_imported) SCAN.pick[rowKey(r)] = on; });
  if (SCAN.def && !SCAN.pick[SCAN.def]) SCAN.def = '';
  if (on && !SCAN.def && !SCAN.keepDefault) {
    const first = pickedRows()[0]; if (first) SCAN.def = rowKey(first);
  }
  render();
}

function fmtSize(bytes) {
  if (!bytes) return '';
  const gb = bytes / 1073741824;
  return gb >= 1 ? gb.toFixed(1) + ' GB' : Math.round(bytes / 1048576) + ' MB';
}

function fmtCtx(n) {
  n = parseInt(n, 10) || 0;
  if (n <= 0) return '\u2014';
  if (n >= 1000000) {
    const m = n / 1000000;
    return (m % 1 ? m.toFixed(1) : String(m)) + 'M';
  }
  if (n >= 1000) return Math.round(n / 1000) + 'k';
  return String(n);
}

function fmtPrice(v) {
  v = Number(v);
  if (!isFinite(v) || v <= 0) return '\u2014';
  if (v < 0.01) return '$' + v.toFixed(4);
  if (v < 1) return '$' + v.toFixed(3);
  return '$' + v.toFixed(2);
}

function fmtPricePair(m) {
  const pin = Number(m.price_input_per_mtok || 0);
  const pout = Number(m.price_output_per_mtok || 0);
  if (pin <= 0 && pout <= 0) return '\u2014';
  return fmtPrice(pin) + ' / ' + fmtPrice(pout);
}

function profileCalibrating(name) {
  const job = PDC.S && PDC.S.status && PDC.S.status.job;
  if (!job || job.kind !== 'calibrate') return false;
  const title = String(job.title || '');
  return title === 'calibrating profile ' + name ||
    title.indexOf('calibrating ' + name + ' (') === 0 ||
    title.indexOf('probing image ' + name + ' (') === 0;
}

function currentCalibration(cal) {
  return cal?.calibrated === true && !cal.calibrated_stale && !cal.image_invalidated
    && (!cal.is_image_model || cal.image_ok === true);
}

function scoreText(cal) {
  return cal.score_measured === false ? 'not measured' : Number(cal.card_score || 0).toFixed(2);
}

// Full (never sliced) backend failure detail for a failed image probe.
function imageFailureDetail(cal) {
  if (!cal || typeof cal !== 'object' || Array.isArray(cal)) return '';
  const err = cal.image_error;
  if (err !== null && err !== undefined && String(err).trim()) return String(err);
  const notes = Array.isArray(cal.notes) ? cal.notes : [];
  for (let i = notes.length - 1; i >= 0; i -= 1) {
    const note = notes[i];
    if (note !== null && note !== undefined && String(note).trim()) return String(note);
  }
  return '';
}

function calLine(cal) {
  if (cal.is_image_model) {
    if (currentCalibration(cal)) {
      const lat = cal.image_latency_s ? ' (' + Number(cal.image_latency_s).toFixed(1) + 's)' : '';
      return t('gui.cal.image_verified', { latency: lat }, '\uD83C\uDFA8 Image \u00B7 \u2713 Verified' + lat);
    }
    const detail = imageFailureDetail(cal);
    if (detail) {
      return t('gui.cal.image_failed', { message: detail },
        '\uD83C\uDFA8 Image \u00B7 \u2717 Probe failed: ' + detail);
    }
    return t('gui.cal.image_badge', null, '\uD83C\uDFA8 Image');
  }
  if (cal.is_hosted) return '\u2601 Hosted API \u2014 uses provider-table defaults automatically';
  if (!cal.calibrated) return 'Not calibrated yet';
  let line = (cal.calibration_partial ? 'Partial calibration on ' : 'Calibrated on ')
    + cal.calibrated_at + ' (score: ' + scoreText(cal);
  const tags = cal.specialties || [];
  if (tags.length) line += ', specialties: ' + tags.join(', ');
  line += ')';
  if (cal.calibrated_stale) line += ' \u2014 stale, re-calibrate';
  return line;
}

function calTitle(cal) {
  if (cal.is_image_model) {
    if (currentCalibration(cal)) {
      return t('gui.cal.image_verified_tip', { at: cal.calibrated_at || '' },
        'Image generation model \u2014 verified ' + (cal.calibrated_at || '') + '.');
    }
    const detail = imageFailureDetail(cal);
    if (detail) {
      return t('gui.cal.image_failed', { message: detail },
        '\uD83C\uDFA8 Image \u00B7 \u2717 Probe failed: ' + detail);
    }
    return t('gui.cal.image_tip', null,
      'Image generation model \u2014 run Probe image to verify endpoint readiness.');
  }
  if (cal.is_hosted) return 'Calibration disabled for hosted models';
  if (!cal.calibrated) return 'Run Calibrate to measure this model and tune its defaults';
  if (!currentCalibration(cal)) return 'Stale calibration — re-calibrate this model.';
  const bits = ['score ' + scoreText(cal),
                'measured ' + cal.calibrated_at + ' (' + cal.calibrated_age_days + 'd ago)'];
  if (cal.calibration_partial) {
    const counts = cal.calibration_counts || {};
    bits.push(`${counts.measured || 0} measured, ${counts.deferred || 0} deferred, ${counts.unavailable || 0} unavailable`,
      'Run full calibration to retry missing measurements.');
  }
  const ch = cal.card_choices || {};
  Object.keys(ch).forEach((k) => {
    const v = ch[k];
    if (v === null || v === undefined || typeof v === 'object') return;
    bits.push(k + ': ' + v);
  });
  return bits.join('\n');
}

function calChips(cal) {
  const chips = [];
  if (cal.is_hosted) { chips.push(h('span', { class: 'chip muted', text: 'Hosted' })); return chips; }
  if (cal.is_image_model) {
    const verified = currentCalibration(cal);
    const detail = verified ? '' : imageFailureDetail(cal);
    chips.push(h('span', {
      class: 'chip ' + (verified ? 'ok' : detail ? 'warn' : ''),
      text: '\uD83C\uDFA8 Image' + (detail ? ' \u2717' : ''),
      title: detail ? calLine(cal) : calTitle(cal),
    }));
    return chips;
  }
  if (!cal.calibrated) { chips.push(h('span', { class: 'chip muted', text: 'Uncalibrated' })); return chips; }
  chips.push(h('span', {
    class: 'chip ' + (currentCalibration(cal) && !cal.calibration_partial ? 'ok' : 'warn'),
    text: !currentCalibration(cal) ? 'Stale' : cal.calibration_partial ? 'Partial' : 'Fresh',
  }));
  if (cal.tok_per_s) chips.push(h('span', { class: 'chip', text: Number(cal.tok_per_s).toFixed(1) + ' tok/s' }));
  if (cal.edit_format) chips.push(h('span', { class: 'chip', text: Math.round(Number(cal.edit_format) * 100) + '% edit-clean' }));
  return chips;
}

function doScan(render) {
  if (SCAN.busy) return;
  SCAN.busy = true; SCAN.err = ''; SCAN.rows = []; SCAN.collapsed = false;
  SCAN.collapsedGroups = {}; SCAN.apiKey = {}; render();
  const body = {};
  const extra = (SCAN.custom || '').trim();
  if (extra) body.urls = [extra];
  if (SCAN.vram) body.vram_gb = parseFloat(SCAN.vram) || 0;
  PDC.api('/api/models/scan', body).then((j) => {
    if (!j || !j.ok) { SCAN.err = 'Scan failed: ' + ((j && j.detail) || 'bad response'); return; }
    const seenRow = {};
    SCAN.rows = (j.models || []).filter((r) => {
      const rk = rowKey(r);
      if (seenRow[rk]) return false;
      seenRow[rk] = 1;
      return true;
    });
    SCAN.pick = {}; SCAN.name = {}; SCAN.def = '';
    SCAN.defaultProfile = j.default_profile || '';
    SCAN.keepDefault = !!j.keep_default;
    SCAN.rows.forEach((r) => {
      const k = rowKey(r);
      SCAN.pick[k] = !r.already_imported;
      SCAN.name[k] = r.suggested_profile_name;
    });
    if (!SCAN.rows.length) {
      SCAN.err = 'No server answered. Start LM Studio / Ollama / llama.cpp, or type its URL above (it must end in /v1 for OpenAI-style servers).';
    } else if (!SCAN.keepDefault) {
      const first = SCAN.rows.filter((r) => SCAN.pick[rowKey(r)])[0];
      if (first) SCAN.def = rowKey(first);
    }
  }).catch(() => {
    SCAN.err = 'Scan failed: the GUI server did not answer.';
  }).finally(() => {
    SCAN.busy = false;
    render();
  });
}

function _isLoopbackUrl(u) {
  const m = String(u || '').match(/^[a-z][a-z0-9+.-]*:\/\/([^/:?#]+)/i);
  if (!m) return false;
  const host = m[1].toLowerCase();
  return host === 'localhost' || host === '127.0.0.1' || host === '0.0.0.0' || host === '::1' || host === '[::1]';
}

function _vramGbFromMemory(mem) {
  const v = mem && mem.vram;
  if (!v) return 0;
  const cards = v.cards || [];
  let gb = 0;
  cards.forEach((c) => { const n = Number(c.total_gb || 0); if (n > gb) gb = n; });
  if (!gb) gb = Number(v.total_gb || 0);
  return gb >= 1 ? Math.round(gb) : 0;
}

function _localGpuVramGb() {
  const mem = PDC.getMemory && PDC.getMemory();
  return _vramGbFromMemory(mem);
}

function doImport(ctx) {
  const sel = pickedRows();
  if (!sel.length) return;
  const typedVram = parseFloat(SCAN.vram) || 0;
  const localVram = typedVram ? 0 : _localGpuVramGb();
  const list = sel.map((r) => {
    const k = rowKey(r);
    const pname = sanitizeName(SCAN.name[k] || r.suggested_profile_name);
    SCAN.name[k] = pname;
    const rowVram = typedVram || (_isLoopbackUrl(r.server_url) ? localVram : 0);
    const item = {
      profile_name: pname, provider: r.provider || '',
      base_url: r.server_url, model: r.model_id,
      context_length: r.context_length || 0, vram_gb: rowVram,
      is_image_model: !!r.is_image_model,
      modality: r.modality || '',
      labels: r.labels || null,
      recipe: r.recipe || '',
      set_default: SCAN.def === k,
    };
    const key = (SCAN.apiKey[normUrl(r.server_url)] || '').trim();
    if (key) item.api_key = key;
    return item;
  });
  const bad = list.filter((m) => !/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(m.profile_name));
  if (bad.length) {
    PDC.toast('Profile names may use letters, digits, - and _: ' + bad.map((m) => '"' + m.profile_name + '"').join(', '), true);
    return;
  }
  if (SCAN.importing) return;
  SCAN.importing = true; ctx.render();
  PDC.api('/api/models/import', { models: list }).then((j) => {
    SCAN.importing = false;
    if (!j || !j.ok) { SCAN.err = 'Import failed: ' + ((j && j.detail) || 'bad response'); ctx.render(); return; }
    const done = {};
    (j.imported || []).concat(j.skipped || []).forEach((nm) => { done[nm] = 1; });
    SCAN.rows.forEach((r) => {
      const k = rowKey(r);
      if (done[SCAN.name[k] || r.suggested_profile_name]) {
        r.already_imported = true;
        SCAN.pick[k] = false;
        if (SCAN.def === k) SCAN.def = '';
      }
    });
    SCAN.collapsed = true;
    ctx.applyImportedData(j);
    PDC.toast((j.imported || []).length + ' profile(s) imported'
      + ((j.skipped || []).length ? ', ' + j.skipped.length + ' already there' : '')
      + (j.default_profile ? '; default is "' + j.default_profile + '"' : ''));
    PDC.refreshState();
  }).catch(() => {
    SCAN.importing = false;
    SCAN.err = 'Import failed: the GUI server did not answer.';
    ctx.render();
  });
}

function calibrateModal(name, mode, ctx) {
  const cal = ((ctx.data && ctx.data.calibration) || {})[name] || {};
  if (cal.is_hosted) {
    const p = ((ctx.file().profiles || {})[name]) || {};
    PDC.toast('Calibration is only for local models. Profile \'' + name + '\' (' + (p.model || '') + ') is a hosted provider model and uses provider-table defaults automatically.', true);
    return;
  }
  if (cal.is_image_model) {
    const imgMsg = t('gui.cal.probe_image_confirm', { name },
      'Probe image profile \u201c' + name + '\u201d?\n\nRuns one fast 512\u00d7512 image check to verify the server and measure latency.');
    PDC.confirm(imgMsg, t('gui.cal.probe_image', null, 'Probe image'), { noPersona: true }).then((ok) => {
      if (!ok) return;
      PDC.api('/api/models/calibrate', { profile: name, mode: 'quick' }).then((j) => {
        if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
        PDC.toast('Probing image profile "' + name + '" \u2014 watch the Output tab.');
        PDC.refreshState();
      });
    });
    return;
  }
  let picked = (mode === 'full') ? 'full' : 'quick';
  const rQuick = h('input', { type: 'radio', name: 'calMode', value: 'quick', checked: picked === 'quick', onchange: () => { if (rQuick.checked) picked = 'quick'; } });
  const rFull = h('input', { type: 'radio', name: 'calMode', value: 'full', checked: picked === 'full', onchange: () => { if (rFull.checked) picked = 'full'; } });
  const body = h('div', {},
    h('p', { style: 'margin:0 0 10px', text: t('gui.cal.choose_mode', { name },
      'Choose calibration depth for \u201c' + name + '\u201d. Progress streams to the Output tab and the tuned model card is saved automatically.') }),
    h('label', { class: 'chk', style: 'display:flex;align-items:flex-start;gap:8px;margin-bottom:8px' },
      rQuick,
      h('span', {},
        h('b', { text: t('gui.cal.mode_quick', null, 'Quick (recommended)') }),
        h('div', { class: 'muted small-text', text: t('gui.cal.mode_quick_desc', null,
          '1 pass per probe (~1\u20132 min). Measures tool calling, edit format, thinking A/B, specialties, temperature, and speed. Ideal for everyday setup and Strata / local-MoE servers.') }))),
    h('label', { class: 'chk', style: 'display:flex;align-items:flex-start;gap:8px' },
      rFull,
      h('span', {},
        h('b', { text: t('gui.cal.mode_full', null, 'Full suite') }),
        h('div', { class: 'muted small-text', text: t('gui.cal.mode_full_desc', null,
          '3 repeats per probe plus long-context needle and capability checks. More thorough, but slower (can take 5\u201315+ min on large or tiered MoE models).') }))));
  PDC.modal(t('gui.cal.title', { name }, 'Calibrate \u201c' + name + '\u201d'), body, [
    { label: t('gui.cal.cancel', null, 'Cancel') },
    { label: t('gui.cal.run', null, 'Run calibration'), primary: true, onclick: () => {
      PDC.api('/api/models/calibrate', { profile: name, mode: picked }).then((j) => {
        if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
        PDC.toast('Calibrating "' + name + '" (' + picked + ') \u2014 watch the Output tab.');
        PDC.refreshState();
      });
    } },
  ], { narrow: true });
}

function calibrateAllModal(labels) {
  PDC.api('/api/settings').then((d) => {
    const cal = d.calibration || {};
    const names = {};
    ['user', 'project'].forEach((w) => {
      Object.keys((d[w] || {}).profiles || {}).forEach((n) => { names[n] = 1; });
    });
    const all = Object.keys(names).sort();
    const local = all.filter((n) => !(cal[n] || {}).is_hosted);
    const hostedCount = all.length - local.length;
    if (!local.length) {
      PDC.toast('No local model profiles to calibrate' + (hostedCount ? ' \u2014 ' + hostedCount + ' hosted profile(s) use provider-table defaults automatically.' : '.'), true);
      return;
    }
    const before = {};
    local.forEach((n) => { before[n] = (cal[n] || {}).calibrated_at || ''; });
    const rows = {};
    const list = h('div', { class: 'calall-list' });
    const checkboxes = {};
    local.forEach((n) => {
      const meta = cal[n] || {};
      const body = ((d.project || {}).profiles || {})[n] || ((d.user || {}).profiles || {})[n] || {};
      const checkbox = h('input', { type: 'checkbox', checked: !currentCalibration(meta), 'aria-label': n });
      checkboxes[n] = checkbox;
      const state = h('span', {
        class: 'calall-state muted',
        text: meta.calibrated
          ? (!currentCalibration(meta) ? t('settings.calall.stale', null, 'stale card') : t('settings.calall.fresh', null, 'fresh card'))
          : t('settings.calall.not_calibrated', null, 'not calibrated'),
      });
      const row = h('label', { class: 'calall-row' },
        checkbox,
        h('b', { class: 'calall-name', text: n }),
        h('span', { class: 'muted small-text mono ellip', text: body.model || '', title: body.model || '' }),
        state);
      rows[n] = { state, row, checkbox };
      list.appendChild(row);
    });
    const selectedNow = () => local.filter((n) => checkboxes[n].checked);
    const reChk = h('input', { type: 'checkbox' });
    const modeSel = h('select', { 'aria-label': t('gui.cal.mode_label', null, 'Calibration mode') }, [
      h('option', { value: 'quick', text: t('gui.cal.mode_quick', null, 'Quick (recommended)') }),
      h('option', { value: 'full', text: t('gui.cal.mode_full', null, 'Full suite') }),
    ]);
    modeSel.value = 'quick';
    const progress = h('div', { class: 'calall-progress muted small-text' });
    const selectAll = h('button', { class: 'small', text: t('settings.calall.select_all', null, 'Select all'), onclick: () => { local.forEach((n) => { checkboxes[n].checked = true; }); updateCount(); } });
    const selectNeeded = h('button', { class: 'small', text: t('settings.calall.select_needed', null, 'Uncalibrated / stale'), onclick: () => { local.forEach((n) => { checkboxes[n].checked = !currentCalibration(cal[n]); }); updateCount(); } });
    const clearSelection = h('button', { class: 'small', text: t('settings.calall.clear', null, 'Clear'), onclick: () => { local.forEach((n) => { checkboxes[n].checked = false; }); updateCount(); } });
    const body = h('div', {},
      h('p', { style: 'margin:0 0 8px', text: t('settings.calall.description', null, 'Choose local profiles to calibrate. Models load one at a time; progress streams to the Output tab.') }),
      h('div', { class: 'row', style: 'margin:0 0 6px;gap:6px;flex-wrap:wrap' }, selectAll, selectNeeded, clearSelection),
      list,
      h('div', { class: 'row', style: 'margin-top:8px;gap:12px;flex-wrap:wrap' },
        h('label', { class: 'chk' }, reChk, t('settings.calall.recalibrate', null, 'Re-calibrate models that already have a fresh card')),
        h('label', { class: 'row', style: 'gap:6px;align-items:center' },
          h('span', { class: 'small-text muted', text: t('gui.cal.mode_label', null, 'Mode') }),
          modeSel)),
      hostedCount ? h('div', { class: 'muted small-text', style: 'margin-top:6px', text: t('settings.calall.hosted_excluded', { n: hostedCount }, hostedCount + ' hosted profile(s) excluded \u2014 hosted provider models use provider-table defaults automatically.') }) : null,
      progress);
    const modal = PDC.modal(labels.title, body, [
      { label: t('gui.cal.cancel', null, 'Cancel') },
      { label: t('settings.calall.stale_only', null, 'Re-calibrate Stale Only'), stay: true, onclick: () => { start(true); } },
      { label: labels.runLabel(selectedNow().length), primary: true, stay: true, onclick: () => { start(false); } },
    ], { onClose: () => { if (timer) clearTimeout(timer); } });
    const foot = modal.box.querySelector('.modal-foot');
    const runButton = foot && foot.lastElementChild;
    const staleButton = foot && foot.children.length > 1 ? foot.children[1] : null;
    let timer = 0, started = false;
    local.forEach((n) => { checkboxes[n].addEventListener('change', updateCount); });
    function updateCount() {
      if (!runButton) return;
      const count = selectedNow().length;
      const label = labels.runLabel(count);
      runButton.textContent = PDC.picardText ? PDC.picardText(label) : label;
      runButton.disabled = count === 0 || started;
      if (staleButton) staleButton.disabled = count === 0 || started;
    }
    updateCount();
    function setState(n, text, cls) {
      rows[n].state.textContent = text;
      rows[n].state.className = 'calall-state ' + (cls || 'muted');
      rows[n].row.classList.toggle('done', cls === 'ok');
    }
    function poll() {
      PDC.api('/api/state').then((st) => {
        const cmap = st.calibration || {};
        let done = 0;
        const selected = selectedNow();
        selected.forEach((n) => {
          const meta = cmap[n] || {};
          if (currentCalibration(meta) && meta.calibrated_at && meta.calibrated_at !== before[n]) {
            setState(n, t('settings.calall.calibrated', null, '\u2713 calibrated'), 'ok');
            done++;
          }
        });
        const j = st.job;
        if (j && j.kind === 'calibrate') {
          progress.textContent = (j.title || t('settings.profile.calibrating', null, 'Calibrating\u2026'))
            + ' \u2014 ' + done + '/' + selected.length + ' ' + t('settings.calall.saved', null, 'profile(s) calibrated');
          timer = setTimeout(poll, 2000);
          return;
        }
        selected.forEach((n) => {
          const meta = cmap[n] || {};
          if (currentCalibration(meta) && meta.calibrated_at && meta.calibrated_at !== before[n]) return;
          setState(n, before[n] && currentCalibration(meta)
            ? t('settings.calall.skipped', null, 'skipped (fresh card)')
            : (meta.calibrated ? t('settings.calall.stale', null, 'stale card') : t('settings.calall.not_calibrated', null, 'not calibrated')), 'muted');
        });
        progress.textContent = t('settings.calall.finished', { done }, 'Finished \u2014 ' + done + ' profile(s) calibrated.');
        PDC.refreshState();
        if (foot) PDC.clear(foot);
        setTimeout(() => { modal.close(); PDC.refreshState(); }, 1600);
      }, () => { timer = setTimeout(poll, 3000); });
    }
    function start(staleOnly) {
      if (started) return;
      const selected = selectedNow();
      if (!selected.length) { updateCount(); return; }
      started = true;
      selected.forEach((n) => { checkboxes[n].disabled = true; });
      selectAll.disabled = selectNeeded.disabled = clearSelection.disabled = true;
      PDC.api('/api/calibrate/all', {
        profiles: selected, recalibrate: reChk.checked,
        stale_only: !!staleOnly, mode: modeSel.value || 'quick',
      }).then((j) => {
        if (!j.ok) {
          PDC.toast(j.detail || 'could not start the calibration', true);
          started = false;
          selected.forEach((n) => { checkboxes[n].disabled = false; });
          selectAll.disabled = selectNeeded.disabled = clearSelection.disabled = false;
          updateCount();
          return;
        }
        if (foot) PDC.clear(foot);
        progress.textContent = t('settings.calall.starting', null, 'Starting\u2026');
        reChk.disabled = true;
        modeSel.disabled = true;
        poll();
      });
    }
  });
}

// ----- named credentials (API Keys tab) --------------------------------------
function loadCreds(render) {
  if (CRED.loading) return;
  CRED.loading = true; CRED.err = ''; render();
  PDC.api('/api/settings/credentials').then((j) => {
    CRED.loading = false; CRED.loaded = true;
    if (!j || j.ok === false) { CRED.err = (j && (j.detail || j.error)) || 'could not load credentials'; CRED.data = null; }
    else CRED.data = j;
    render();
  }, () => { CRED.loading = false; CRED.err = 'could not reach the credentials endpoint'; render(); });
}

function credStatus(r) {
  if (r.kind === 'keyring') return '\uD83D\uDD11 Keyring';
  if (r.kind === 'env') return 'Env: ' + r.env;
  if (r.kind === 'missing_env') return 'Env: ' + r.env + ' (unset)';
  return 'Missing';
}

function credSave(render) {
  if (CRED.busy) return;
  const f = CRED.form;
  if (!String(f.id || '').trim()) { PDC.toast('Give the credential a name (e.g. deepseek:coding_plan).', true); return; }
  CRED.busy = true; CRED.err = ''; render();
  const payload = {
    id: f.id.trim(), provider: f.provider.trim(), label: f.label.trim(),
    billing_mode: f.billing, store: f.store, file: 'user',
  };
  if (f.store === 'env') payload.api_key_env = f.env.trim();
  else payload.secret = f.secret;
  PDC.api('/api/settings/credentials', payload).then((j) => {
    CRED.busy = false;
    if (!j || !j.ok) { CRED.err = (j && j.detail) || 'could not store the credential'; render(); return; }
    CRED.data = j;
    CRED.form = { id: '', provider: '', label: '', billing: 'payg', secret: '', env: '', store: 'keyring' };
    PDC.toast('Credential stored.');
    render();
  }, () => { CRED.busy = false; CRED.err = 'could not store the credential'; render(); });
}

function credTest(id, render) {
  if (CRED.testing[id]) return;
  CRED.testing[id] = true; CRED.test[id] = null; render();
  PDC.api('/api/settings/credentials/test', { id }).then((j) => {
    CRED.testing[id] = false;
    CRED.test[id] = (j && (j.ok === true || j.resolved)) ? 'ok' : ('failed: ' + ((j && j.detail) || 'missing'));
    render();
  }, () => { CRED.testing[id] = false; CRED.test[id] = 'failed'; render(); });
}

function credDelete(id, render) {
  PDC.confirm('Delete credential "' + id + '"? Its keyring secret and its [credentials.<id>] table are removed (a .bak copy of the config is kept).', 'Delete', true).then((ok) => {
    if (!ok) return;
    PDC.api('/api/settings/credentials/delete', { id }).then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'could not delete', true); return; }
      CRED.data = j; PDC.toast('Credential deleted.');
      render();
    }).catch(() => PDC.toast('Could not reach the GUI server.', true));
  });
}

function promptSecret(title, okLabel, placeholder) {
  return new Promise((resolve) => {
    let done = false;
    const inp = h('input', {
      type: 'password',
      value: '',
      class: 'grow mono',
      autocomplete: 'off',
      spellcheck: false,
      placeholder: placeholder || '',
    });
    const m = PDC.modal(title || 'Enter secret', h('div', { class: 'row' }, inp), [
      {
        label: PDC.personaLabel ? PDC.personaLabel('cancel', 'Cancel') : 'Cancel',
        title: PDC.picardTitle ? (PDC.picardTitle('Cancel') || null) : null,
        onclick: () => { if (!done) { done = true; resolve(null); } },
      },
      {
        label: (PDC.personaLabel && PDC.personaLabel('confirm', '')) || (PDC.picardText ? PDC.picardText(okLabel || 'OK') : (okLabel || 'OK')),
        title: PDC.picardTitle ? (PDC.picardTitle(okLabel || 'OK') || null) : null,
        primary: true,
        noPersona: true,
        onclick: () => { if (!done) { done = true; resolve(inp.value.trim()); } },
      },
    ], { narrow: true, onClose: () => { if (!done) resolve(null); } });
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        if (!done) {
          done = true;
          const v = inp.value.trim();
          m.close();
          resolve(v);
        }
      }
    });
    setTimeout(() => { inp.focus(); }, 30);
  });
}

function credRotate(id, render) {
  if (!PDC.modal) { PDC.toast('Rotation needs the modal helper.', true); return; }
  promptSecret('New API key for "' + id + '" (stored in the OS keyring):', 'Rotate', 'Paste new API key').then((v) => {
    if (v === null) return;
    PDC.api('/api/settings/credentials', { id, store: 'keyring', secret: v, file: 'user' }).then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'could not rotate', true); return; }
      CRED.data = j; PDC.toast('Key rotated.');
      render();
    }).catch(() => PDC.toast('Could not reach the GUI server.', true));
  });
}

function credentialsTab(render) {
  if (!CRED.loaded && !CRED.loading) loadCreds(render);
  const box = h('div', {});
  box.appendChild(h('div', { class: 'note-box' },
    h('b', { text: t('settings.creds.title', null, 'Providers & API Keys') }),
    h('div', {
      class: 'small-text',
      text: t('settings.creds.help', null, 'Named credential slots (deepseek:coding_plan vs deepseek:payg) stored in the OS keyring or an environment variable. Keys are never written into config.toml; each slot keeps its own rate-limit cooldown and billing mode.'),
    })));
  if (CRED.err) box.appendChild(h('div', { class: 'note-box err', text: CRED.err }));
  const f = CRED.form;
  const storeSel = h('select', {}, [['keyring', 'OS keyring'], ['env', 'Environment variable']].map((o) => h('option', { value: o[0], text: o[1] })));
  storeSel.value = f.store;
  storeSel.addEventListener('change', () => { f.store = storeSel.value; render(); });
  const billingSel = h('select', {}, ((CRED.data && CRED.data.billing_modes) || ['payg', 'token_plan', 'coding_plan', 'free']).map((b) => h('option', { value: b, text: b })));
  billingSel.value = f.billing;
  billingSel.addEventListener('change', () => { f.billing = billingSel.value; });
  const field = (label, inp) => h('div', {}, h('label', { text: label }), inp);
  const idIn = h('input', { type: 'text', class: 'mono', value: f.id, autocomplete: 'off', spellcheck: false, placeholder: 'deepseek:coding_plan' });
  idIn.addEventListener('input', () => { f.id = idIn.value; });
  const provIn = h('input', { type: 'text', class: 'mono', value: f.provider, autocomplete: 'off', spellcheck: false, placeholder: 'deepseek / zai / gemini\u2026' });
  provIn.addEventListener('input', () => { f.provider = provIn.value; });
  const lblIn = h('input', { type: 'text', value: f.label, autocomplete: 'off', spellcheck: false, placeholder: 'Coding plan' });
  lblIn.addEventListener('input', () => { f.label = lblIn.value; });
  const secretIn = h('input', { type: 'password', class: 'mono', value: f.secret, autocomplete: 'off', placeholder: 'API key (keyring only)' });
  secretIn.addEventListener('input', () => { f.secret = secretIn.value; });
  const envIn = h('input', { type: 'text', class: 'mono', value: f.env, autocomplete: 'off', spellcheck: false, placeholder: 'DEEPSEEK_API_KEY' });
  envIn.addEventListener('input', () => { f.env = envIn.value; });
  box.appendChild(h('div', { class: 'form' },
    h('div', { class: 'row', style: 'gap:8px;flex-wrap:wrap' },
      field('id', idIn), field('provider', provIn), field('label', lblIn),
      field('billing mode', billingSel), field('store', storeSel)),
    f.store === 'env' ? field('env var', envIn) : field('API key', secretIn),
    h('div', { class: 'row', style: 'margin-top:8px' },
      h('button', { class: 'primary', text: CRED.busy ? 'Storing\u2026' : 'Store key', disabled: CRED.busy, onclick: () => credSave(render) }))));
  if (CRED.loading) { box.appendChild(h('div', { class: 'tip', text: 'Loading credentials\u2026' })); return box; }
  const rows = (CRED.data && CRED.data.credentials) || [];
  if (!rows.length) {
    box.appendChild(h('div', { class: 'tip', text: t('settings.creds.empty', null, 'No named credentials yet. Store a key above to keep it out of config.toml.') }));
    return box;
  }
  rows.forEach((r) => {
    const test = CRED.testing[r.id] ? 'Testing\u2026' : (CRED.test[r.id] || 'Test');
    const card = h('div', { class: 'note-box', style: 'margin-bottom:10px' });
    card.appendChild(h('div', { class: 'row' },
      h('b', { class: 'mono', text: r.id }),
      r.label ? h('span', { class: 'tag', text: r.label }) : null,
      h('span', { class: 'tag' + (r.kind === 'missing' ? ' err' : ''), text: credStatus(r) }),
      h('span', { class: 'muted small-text', text: 'billing: ' + (r.billing_mode || 'payg') }),
      h('span', { class: 'grow' })));
    card.appendChild(h('div', { class: 'row', style: 'margin-top:6px' },
      h('button', { class: 'small', text: test, disabled: !!CRED.testing[r.id], onclick: () => credTest(r.id, render) }),
      h('button', { class: 'small', text: 'Rotate', onclick: () => credRotate(r.id, render) }),
      h('button', { class: 'small danger', text: 'Delete', onclick: () => credDelete(r.id, render) })));
    if (CRED.test[r.id] && CRED.test[r.id] !== 'ok') {
      card.appendChild(h('div', { class: 'muted small-text', text: CRED.test[r.id] }));
    }
    box.appendChild(card);
  });
  return box;
}

// ----- auto-tune universal settings ------------------------------------------
const TUNE_Q = [
  ['hardware', 'Model hardware', [
    ['lt8', '\u2264 8 GB VRAM \u2014 small GPU / iGPU / CPU-only'],
    ['8to16', '8\u201316 GB VRAM \u2014 one mid GPU'],
    ['16to24', '16\u201324 GB VRAM \u2014 strong single GPU'],
    ['gt24', '> 24 GB VRAM \u2014 multi-GPU or server card'],
    ['hosted', 'no local GPU \u2014 hosted API (token money, not VRAM)']]],
  ['model', 'Model class', [
    ['small', 'small (up to \u2248 8B) \u2014 format slips, needs guard rails'],
    ['medium', 'mid-size (\u2248 9\u201330B) \u2014 solid with structure'],
    ['large', 'large (\u2265 \u2248 70B) \u2014 holds whole patches unaided'],
    ['hosted', 'frontier / hosted model']]],
  ['codebase', 'Typical codebase', [
    ['small', 'small \u2014 tens of files'],
    ['medium', 'medium \u2014 hundreds of files'],
    ['large', 'large \u2014 1000+ files, many packages']]],
  ['priority', 'What should settings optimise for?', [
    ['token_saver', 'token/latency savings \u2014 finish cheap and fast'],
    ['balanced', 'balance \u2014 the recommended middle'],
    ['thorough', 'answer quality \u2014 spend more model calls']]],
  ['dual_gpu', 'GPU layout (optional)', [
    ['none', 'single GPU (or hosted) \u2014 one model does everything'],
    ['dual24_8', 'Dual-GPU \u2014 24 GB architect + 8 GB Scout on a second port'],
    ['dual24_16', 'Dual-GPU \u2014 24 GB architect + 16 GB Scout on a second port']]],
];

function tunePayload(extra) {
  return {
    hardware: TUNE.hardware, model: TUNE.model,
    codebase: TUNE.codebase, priority: TUNE.priority,
    dual_gpu: TUNE.dual_gpu, ...(extra || {}),
  };
}

function pairFromAutotune(rec, ctx) {
  const f = ctx.file();
  const current = (f.settings || {});
  const names = Object.keys(f.profiles || {});
  const architect = (ctx.data.active_profile && names.indexOf(ctx.data.active_profile) >= 0)
    ? ctx.data.active_profile : (current.default_profile || '');
  if (!architect) { PDC.toast('Pick an architect profile first.', true); return; }
  const spec = rec.scout_spec || {};
  PDC.api('/api/settings/scout', {
    architect, scout: rec.suggested_scout_name || 'scout',
    create_scout: true, scout_base_url: spec.base_url,
    scout_model: spec.model, scout_vram_gb: spec.vram_gb,
    scout_tier: spec.tier,
  }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'could not create the scout', true); return; }
    ctx.setPairResult(j);
    PDC.toast('Scout + Architect pairing saved.');
    PDC.refreshState();
    ctx.render();
  });
}

function autotuneTab(ctx) {
  const box = h('div', {});
  box.appendChild(h('div', { class: 'note-box' },
    h('b', { text: 'Auto-Tune Universal Settings' }),
    h('div', { class: 'small-text', text: 'Answer four questions and pedacito computes the universal budgets and editing guard rails that fit that machine: read and gather sizes, step and call caps, answer verification, the incremental edit loop. Nothing is written until you press Apply, and the current file is kept as a .bak copy.' })));
  const form = h('div', { class: 'form' });
  TUNE_Q.forEach((q) => {
    const sel = h('select', {}, q[2].map((o) => h('option', { value: o[0], text: o[1] })));
    sel.value = TUNE[q[0]];
    sel.addEventListener('change', () => { TUNE[q[0]] = sel.value; TUNE.result = null; });
    form.appendChild(h('label', { text: q[1] }));
    form.appendChild(sel);
  });
  const run = h('button', {
    class: 'primary',
    text: TUNE.busy ? 'Computing\u2026' : (TUNE.result ? 'Update preview' : 'Preview recommendation'),
    disabled: TUNE.busy,
    onclick: () => {
      if (TUNE.busy) return;
      TUNE.busy = true; TUNE.err = ''; ctx.render();
      PDC.api('/api/settings/autotune', tunePayload()).then((j) => {
        if (!j || !j.ok) { TUNE.err = (j && j.detail) || 'the server refused the request'; TUNE.result = null; }
        else TUNE.result = j;
      }).catch(() => {
        TUNE.err = 'The GUI server did not answer.';
        TUNE.result = null;
      }).finally(() => {
        TUNE.busy = false;
        ctx.render();
      });
    },
  });
  box.appendChild(form);
  box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' }, run,
    h('span', { class: 'muted small-text grow', text: 'pure arithmetic \u2014 the preview costs no tokens and touches no file' })));
  if (TUNE.err) box.appendChild(h('div', { class: 'note-box err', text: TUNE.err }));
  if (!TUNE.result) return box;
  const rows = TUNE.result.changes || [];
  const changed = rows.filter((r) => String(r.value) !== String(r.current));
  const table = h('table', { class: 'tune-table' },
    h('thead', {}, h('tr', {}, h('th', { text: 'setting' }), h('th', { text: 'current' }),
      h('th', { text: 'recommended' }), h('th', { text: 'why' }))),
    h('tbody', {}, rows.map((r) => {
      const diff = String(r.value) !== String(r.current);
      return h('tr', { class: diff ? 'diff' : 'same' },
        h('td', { class: 'mono small-text', text: r.key }),
        h('td', { class: 'mono small-text muted', text: String(r.current) }),
        h('td', { class: 'mono small-text', text: String(r.value) }),
        h('td', { class: 'small-text muted', text: r.reason }));
    })));
  box.appendChild(h('div', {
    class: 'muted small-text', style: 'margin:10px 0 4px',
    text: changed.length ? changed.length + ' of ' + rows.length + ' settings would change:'
      : 'Your universal settings already match this recommendation.',
  }));
  box.appendChild(table);
  box.appendChild(h('div', { class: 'row', style: 'margin-top:12px' },
    h('button', {
      class: 'primary',
      text: 'Apply Recommended Universal Settings',
      disabled: !changed.length || TUNE.busy,
      onclick: () => {
        if (TUNE.busy) return;
        PDC.confirm('Write these ' + changed.length + ' universal settings into the user config?\n\nThe file as it stands is kept as config.toml.bak first. Profile-level overrides keep winning over these values.', 'Apply it').then((ok) => {
          if (!ok) return;
          TUNE.busy = true; TUNE.err = ''; ctx.render();
          PDC.api('/api/settings/autotune', tunePayload({ apply: true })).then((j) => {
            if (!j || !j.ok) { TUNE.err = (j && j.detail) || 'the server refused the request'; return; }
            if (j.payload) ctx.applyPayload(j.payload);
            TUNE.result = null;
            PDC.toast('Universal settings applied (' + (j.changes || []).length + ' written).');
            PDC.refreshState();
          }).catch(() => {
            TUNE.err = 'The GUI server did not answer.';
          }).finally(() => {
            TUNE.busy = false;
            ctx.render();
          });
        });
      },
    }),
    h('span', { class: 'muted small-text grow', text: changed.length ? 'applies the rows above to [universal] in ' + (ctx.file().path || 'the user config') : 'nothing to apply' })));
  if (TUNE.result.dual_gpu) {
    const rec = TUNE.result.dual_gpu;
    box.appendChild(h('div', { class: 'note-box', style: 'margin-top:12px' },
      h('b', { text: 'Dual-GPU pairing recommended: 24 GB architect + ' + rec.scout_vram_gb + ' GB Scout' }),
      h('div', { class: 'small-text', text: rec.reason }),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', { class: 'primary', text: 'Create starter Scout & pair\u2026', onclick: () => pairFromAutotune(rec, ctx) }),
        h('span', { class: 'muted small-text grow', text: 'writes [profiles.' + (rec.suggested_scout_name || 'scout') + '] on ' + (rec.scout_spec || {}).base_url + ' and sets default_profile + scout_profile in one edit' }))));
  }
  return box;
}

// ----- updates & optional extras ---------------------------------------------
function loadUpdateState(UPD, render) {
  if (UPD.busy) return;
  UPD.busy = true;
  PDC.api('/api/update').then((j) => {
    UPD.busy = false; UPD.loaded = true; UPD.data = j; UPD.err = ''; render();
  }, () => {
    UPD.busy = false; UPD.loaded = true;
    UPD.err = 'The GUI server did not answer.';
    render();
  });
}

function checkUpdateNow(UPD, render) {
  UPD.busy = true; UPD.err = ''; render();
  PDC.api('/api/update/check', {}).then((j) => {
    UPD.busy = false; UPD.loaded = true;
    UPD.data = UPD.data || {};
    if (j && j.update) {
      UPD.data.update = j.update;
      if (j.update.detail === 'disabled') UPD.data.check_for_updates = false;
    }
    render();
    PDC.refreshState();
  }, () => {
    UPD.busy = false; UPD.err = 'The GUI server did not answer.'; render();
  });
}

function checkedAtText(sec) {
  if (!sec) return '';
  try { return new Date(sec * 1000).toLocaleString(); }
  catch (e) { return ''; }
}

function loadDeps(DEPS, render) {
  if (DEPS.busy) return;
  DEPS.busy = true;
  PDC.api('/api/deps').then((j) => {
    DEPS.busy = false; DEPS.loaded = true;
    DEPS.data = j && j.extras ? j.extras : []; DEPS.err = ''; render();
  }, () => {
    DEPS.busy = false; DEPS.loaded = true;
    DEPS.err = 'The GUI server did not answer.'; render();
  });
}

function pollDepsStatus(DEPS, render) {
  if (DEPS._pollTimer) return;
  const tick = () => {
    PDC.api('/api/deps/status').then((st) => {
      if (!st || !st.ok) return;
      DEPS.lines = st.lines || [];
      DEPS.postInstallNotice = st.post_install_notice || '';
      DEPS.postInstallArgv = Array.isArray(st.post_install_argv) ? st.post_install_argv : [];
      if (st.running) {
        DEPS.installing = st.name || DEPS.installing || 'extra';
        DEPS._pollTimer = setTimeout(tick, 500);
        render();
        return;
      }
      DEPS._pollTimer = null;
      const wasInstalling = DEPS.installing;
      DEPS.installing = '';
      if (st.done && wasInstalling) {
        if (st.success) {
          DEPS.data = null;
          loadDeps(DEPS, render);
          PDC.toast(PDC.lang === 'es'
            ? 'Instalado \u201c' + (st.name || wasInstalling) + '\u201d.'
            : 'Installed \u201c' + (st.name || wasInstalling) + '\u201d.');
        } else {
          DEPS.err = st.detail || ('Install of \u201c' + (st.name || wasInstalling) + '\u201d failed.');
        }
      }
      render();
    }, () => {
      DEPS._pollTimer = null;
    });
  };
  tick();
}

function installChromium(DEPS, render) {
  const es = PDC.lang === 'es';
  const argvList = (DEPS.postInstallArgv && DEPS.postInstallArgv.length)
    ? DEPS.postInstallArgv
    : ['python', '-m', 'playwright', 'install', 'chromium'];
  const argvText = argvList.join(' ');
  const btnLabel = t('settings.deps.install_chromium', null, es ? 'Instalar Chromium' : 'Install Chromium');
  const msg = es
    ? '\u00bfInstalar el binario de Chromium para Playwright?\n\nEjecuta:\n  ' + argvText + '\n\nEsto descarga e instala el navegador Chromium para la automatizaci\u00f3n web.'
    : 'Install the Playwright Chromium browser binary?\n\nRuns:\n  ' + argvText + '\n\nThis downloads and installs Chromium for browser automation.';
  PDC.confirm(msg, btnLabel, true).then((ok) => {
    if (!ok) return;
    DEPS.installing = 'playwright-chromium';
    DEPS.err = '';
    DEPS.lines = [];
    render();
    PDC.api('/api/deps/install', { post_install: 'browser', confirm: true }).then((j) => {
      if (j && j.ok && j.started) {
        pollDepsStatus(DEPS, render);
        return;
      }
      DEPS.installing = '';
      if (j && j.ok) {
        DEPS.postInstallNotice = '';
        DEPS.postInstallArgv = [];
        DEPS.data = null;
        loadDeps(DEPS, render);
        PDC.toast(es ? 'Chromium instalado.' : 'Installed Chromium.');
      } else {
        DEPS.err = (j && (j.detail || j.error)) || (es ? 'Fall\u00f3 la instalaci\u00f3n de Chromium.' : 'Install of Chromium failed.');
        render();
      }
    }, () => {
      DEPS.installing = '';
      DEPS.err = es ? 'El servidor GUI no respondi\u00f3.' : 'The GUI server did not answer.';
      render();
    });
  });
}

function cancelExtra(DEPS, render) {
  PDC.api('/api/deps/cancel', {}).then(() => {
    DEPS.err = 'Cancelling\u2026';
    render();
  });
}

function installExtra(DEPS, name, render) {
  const status = DEPS.data.filter((s) => s.name === name)[0] || {};
  const argv = (status.install_argv || []).join(' ');
  PDC.confirm(
    'Install the \u201c' + name + '\u201d extra?\n\nRuns:\n  ' + argv +
    '\n\nThis downloads and installs ' + (status.packages || []).join(', ') +
    ' into the ' + (status.install_method || 'pip') + ' environment.',
    'Install', true).then((ok) => {
      if (!ok) return;
      DEPS.installing = name; DEPS.err = ''; DEPS.lines = []; render();
      PDC.api('/api/deps/install', { name, confirm: true }).then((j) => {
        if (j && j.ok && j.started) {
          pollDepsStatus(DEPS, render);
          return;
        }
        DEPS.installing = '';
        if (j && j.ok) { DEPS.data = null; loadDeps(DEPS, render); PDC.toast('Installed \u201c' + name + '\u201d.'); }
        else { DEPS.err = (j && (j.detail || j.error)) || ('Install of \u201c' + name + '\u201d failed.'); render(); }
      }, () => { DEPS.installing = ''; DEPS.err = 'The GUI server did not answer.'; render(); });
    });
}

function previewExtra(name) {
  PDC.api('/api/deps/install', { name, dry_run: true }).then((j) => {
    PDC.modal('Preview install \u2014 ' + name,
      h('div', { class: 'note-box mono', text: (j && j.argv ? j.argv.join(' ') : (j && j.detail) || 'no command') }),
      [{ label: t('common.close', null, 'Close') }]);
  });
}

function depsSection(DEPS, render) {
  if (!DEPS.loaded && !DEPS.busy) loadDeps(DEPS, render);
  if (!DEPS.statusChecked) {
    DEPS.statusChecked = true;
    pollDepsStatus(DEPS, render);
  }
  const extras = DEPS.data || [];
  const rows = extras.map((s) => {
    const installed = s.installed;
    return h('div', { class: 'prow' },
      h('div', { class: 'prow-main' },
        h('div', { class: 'prow-head' },
          h('b', { class: 'prow-name', text: s.name }),
          h('span', { class: 'tag ' + (installed ? 'act' : ''), text: installed ? 'installed' : 'not installed' })),
        h('div', { class: 'prow-sub mono ellip', text: (s.packages || []).join(', '), title: (s.packages || []).join(', ') }),
        h('div', { class: 'prow-cal small-text muted', text: 'install: ' + (s.install_argv || []).join(' ') })),
      h('span', { class: 'prow-actions' },
        h('button', { class: 'small', text: 'Preview', title: 'show the install command without running it', onclick: () => previewExtra(s.name) }),
        installed
          ? h('button', { class: 'small ghost', disabled: true, text: 'Installed' })
          : h('button', {
              class: 'small primary',
              text: DEPS.installing === s.name ? 'Installing\u2026' : 'Install',
              disabled: DEPS.installing !== '',
              title: 'install ' + (s.packages || []).join(', '),
              onclick: () => installExtra(DEPS, s.name, render),
            })));
  });
  return h('div', { style: 'margin-top:16px' },
    h('div', { class: 'note-box' },
      h('b', { text: 'Optional extras' }),
      h('div', {
        class: 'small-text',
        text: 'Vision (Pillow), Browser (Playwright) and Keyring are optional packages. Installing one runs ' +
          (extras[0] ? extras[0].install_method : 'pip') + ' with the command shown; nothing runs until you confirm.',
      })),
    h('div', { style: 'margin-top:8px' }, rows),
    DEPS.installing
      ? h('div', { style: 'margin-top:8px; display:flex; align-items:center; gap:8px' },
          h('span', { class: 'small-text muted', text: 'Installing \u201c' + DEPS.installing + '\u201d\u2026' }),
          h('button', { class: 'small', text: 'Cancel', onclick: () => cancelExtra(DEPS, render) }))
      : null,
    (DEPS.postInstallNotice || (DEPS.postInstallArgv && DEPS.postInstallArgv.length))
      ? h('div', { class: 'note-box', style: 'margin-top:8px' },
          h('div', { class: 'small-text', text: DEPS.postInstallNotice || (DEPS.postInstallArgv || []).join(' ') }),
          (DEPS.postInstallArgv && DEPS.postInstallArgv.length)
            ? h('div', { class: 'small-text mono muted', style: 'margin-top:4px', text: DEPS.postInstallArgv.join(' ') })
            : null,
          h('div', { class: 'row', style: 'margin-top:8px' },
            h('button', {
              class: 'small primary',
              text: t('settings.deps.install_chromium', null, PDC.lang === 'es' ? 'Instalar Chromium' : 'Install Chromium'),
              disabled: DEPS.installing !== '',
              onclick: () => installChromium(DEPS, render),
            })))
      : null,
    (DEPS.lines && DEPS.lines.length)
      ? h('pre', { class: 'note-box mono small-text', style: 'max-height:180px; overflow:auto; margin-top:8px', text: DEPS.lines.join('\n') })
      : null,
    DEPS.err ? h('div', { class: 'note-box err', text: DEPS.err }) : null);
}

// ----- semantic router card (All settings tab) -------------------------------
function routerCard(d, save) {
  const sr = (d && d.semantic_router) || {};
  const saveRouter = (changes) => {
    save({ file: 'user', profile: null, changes, removes: [] }, '/api/settings/set',
      t('settings.router.saved', null, 'Semantic router settings saved.'));
  };
  const chk = h('input', {
    type: 'checkbox', checked: !!sr.enabled,
    onchange: (e) => { saveRouter({ semantic_router_enabled: !!e.target.checked }); },
  });
  const models = (sr.models || []).slice();
  if (sr.model && models.indexOf(sr.model) < 0) models.unshift(sr.model);
  const sel = h('select', {
    class: 'small', title: t('settings.router.model_hint', null, 'Model2vec weights used by the router.'),
    onchange: (e) => { saveRouter({ semantic_router_model: e.target.value }); },
  }, models.map((m) => h('option', { value: m, text: m })));
  sel.value = sr.model || '';
  const thr = h('input', {
    type: 'number', min: '0', max: '1', step: '0.05', class: 'small', style: 'width:5em',
    value: String(sr.threshold != null ? sr.threshold : 0.65),
    title: t('settings.router.threshold_hint', null, 'Minimum confidence (0.0 to 1.0) for a semantic verdict to win.'),
    onchange: (e) => {
      const v = Number(e.target.value);
      if (!isFinite(v)) { e.target.value = String(sr.threshold != null ? sr.threshold : 0.65); return; }
      saveRouter({ semantic_router_threshold: Math.min(1, Math.max(0, v)) });
    },
  });
  const pkg = sr.router_available
    ? h('span', { class: 'badge', text: t('settings.router.installed', null, 'package installed') })
    : h('span', { class: 'badge', text: t('settings.router.missing', null, 'package not installed') + ' \u2014 ' + (sr.install_hint || "pip install 'pedacito[router]'") });
  return h('section', { class: 'note-box', style: 'margin:0 0 10px' },
    h('div', { class: 'row small-text', style: 'gap:8px;flex-wrap:wrap;align-items:center' },
      h('b', { text: t('settings.router.title', null, 'Semantic router (CPU, optional)') }),
      pkg),
    h('div', {
      class: 'muted small-text', style: 'margin:4px 0 8px',
      text: t('settings.router.help', null, 'Off by default. When on, a small CPU embedding model helps choose the chat route and specialist tag after the built-in guards. Missing or unsure answers fall back to the heuristic; nothing is sent to a model server.'),
    }),
    h('div', { class: 'row small-text', style: 'gap:10px;flex-wrap:wrap;align-items:center' },
      h('label', { class: 'chk' }, chk, ' ', t('settings.router.enabled', null, 'Use the semantic router')),
      h('span', { class: 'muted', text: t('settings.router.model', null, 'Model') + ':' }), sel,
      h('span', { class: 'muted', text: t('settings.router.threshold', null, 'Threshold') + ':' }), thr));
}

export {
  CLOUD, HC, SCAN,
  currentCalibration, modelError, modelField,
  executionModeControl, thinkingLabel,
  autotuneTab, buildHcRender, calChips, calLine, calTitle, calibrateAllModal,
  calibrateModal, checkUpdateNow, checkedAtText, credentialsTab, depsSection,
  doImport, doScan, fmtCtx, fmtPrice, fmtPricePair, fmtSize, groupRows,
  hcApplyPreset, hcPicked, hcPreset, hcProbe, hcSeed, hcSetPicks, hcVisible,
  loadPresets, loadUpdateState, normUrl, openHostedDialog, openHostedRescan,
  pickedRows, profileCalibrating, routerCard, rowKey, sanitizeName, setPicks,
  wizard, importKeepDefaultControl, hostedRescanButton, hcImportBody,
};
