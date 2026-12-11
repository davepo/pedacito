// Settings: edit profiles and every setting in the user or project config
// file. The server patches the TOML text in place (comments survive), checks
// it with the loader's own rules, and keeps the old file as <name>.bak.
(function () {
  'use strict';
  var PDC = window.PDC, h = PDC.h;
  var t = function (key, vars, fb) {
    return (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
  };
  var picardText = function (label) {
    return PDC.picardText ? PDC.picardText(label) : label;
  };
  var picardTitle = function (label, baseTitle) {
    return PDC.picardTitle ? PDC.picardTitle(label, baseTitle) : (baseTitle || '');
  };

  var COMMON = ['base_url', 'api_key', 'model', 'tier', 'vram_gb', 'json_mode', 'timeout',
    'allow_write', 'allow_shell', 'allow_browser', 'allow_screenshots', 'semantic_search', 'review',
    'scout_profile', 'specialties', 'enforce_json_schema', 'language', 'llm_reply_language'];
  // Profile overrides that the editor surfaces up front, in their own boxed
  // group: how the model thinks, plans, and lands edits (see modelcard.choose
  // \u2014 these are exactly the keys a calibration writes into a profile).
  var REASONING = ['thinking_level', 'max_thinking_level',
    'allow_orchestrator_thinking_override', 'disable_thinking',
    'thinking_suffix', 'step_reasoning_first',
    'incremental_edit_loop', 'edit_plan_brief', 'dynamic_tool_pruning',
    'prompt_pack', 'answer_mode', 'edit_style', 'tool_mode', 'best_of',
    'fuzzy_match', 'temperature', 'temperature_answer',
    'max_output_tokens', 'context_tokens'];
  var THINKING_FALLBACKS = {
    default: 'Default', off: 'Off', on: 'On',
    low: 'Low', medium: 'Medium', high: 'High', xhigh: 'xHigh'
  };
  function thinkingLabel(c) {
    var k = String(c || '').trim().toLowerCase();
    return t('gui.thinking.level.' + k, null, THINKING_FALLBACKS[k] || c);
  }
  function profileThinkingSpec() {
    if (!X || X.tab !== 'profiles' || !X.profile) return null;
    return ((X.data && X.data.thinking_specs) || {})[X.profile] || null;
  }
  var X = null;      // {data, which, tab, profile, target, pending, modal, body}
  // Model discovery lives outside X: its state survives switching tabs, and a
  // scan is read-only, so re-rendering must not throw the results away.
  var SCAN = { busy: false, rows: [], err: '', custom: '', vram: '',
               pick: {}, name: {}, def: '', importing: false,
               collapsed: false, collapsedGroups: {}, apiKey: {} };
  // Same for the Auto-Tune wizard: the answers and the preview survive
  // switching to another settings tab and back.
  var TUNE = { hardware: 'hosted', model: 'medium', codebase: 'medium',
               priority: 'balanced', dual_gpu: 'none',
               result: null, err: '', busy: false };
  // Dual-GPU Scout + Architect pairing form state (Profiles tab). The panel
  // starts collapsed: it is a one-time setup that must not push the profile
  // editor below the fold on every visit.
  var PAIR = { open: false, architect: '', scout: '', starter: false,
               newName: 'scout', base: 'http://localhost:11434/v1',
               model: 'qwen3:4b', vram: '8', tier: 'small', busy: false,
               msg: '' };
  // Named MCP servers tab: the server list and its live tool inventory are
  // loaded on first open and refreshed after every write.
  var MCP = { data: null, recipes: null, loading: false, err: '', test: {}, testing: {} };
  // Providers & API Keys tab (F-04 / WP-9012): named credential slots stored in
  // the OS keyring (or as an api_key_env name), with test/rotate/delete.
  var CRED = { data: null, loaded: false, loading: false, err: '',
               test: {}, testing: {}, busy: false,
               form: { id: '', provider: '', label: '', billing: 'payg',
                       secret: '', env: '', store: 'keyring' } };
  // And for the hosted-provider dialog: the catalog starts as the built-in
  // fallback (always renders instantly) and is replaced once
  // GET /api/providers/presets answers. HC holds the dialog's own state, so
  // a half-finished connect/import survives re-renders and reopen.
  var CLOUD = { presets: (PDC.FALLBACK_PROVIDER_CATALOG || []).slice(),
                fetched: false };
  var HC = { preset: '', base: '', key: '', env: '', busy: false,
             refreshing: false, probed: false, verified: false, err: '',
             models: [], pick: {}, name: {}, def: '', search: '',
             importing: false, modal: null, body: null };
  // Updates tab: the last GET/POST /api/update answer. Kept outside X so
  // switching to another tab and back does not fire another check.
  var UPD = { data: null, loaded: false, busy: false, err: '' };
  // Optional extras (pedacito.deps): last GET /api/deps answer + install state.
  var DEPS = { data: null, loaded: false, busy: false, err: '', installing: '' };
  var liveCalFingerprint = null, liveCalJob = '', liveSettingsBusy = false,
      liveSettingsAgain = false;

  PDC.openSettings = function (opts) {
    opts = opts || {};
    X = { data: null, which: opts.which || 'user',
          tab: opts.tab || 'discovery', profile: opts.profile || '',
          target: opts.target || '', pending: {}, models: [],
          search: opts.search || '', focusSearch: !!opts.search };
    liveCalFingerprint = null;
    liveCalJob = '';
    UPD = { data: null, loaded: false, busy: false, err: '' };
    DEPS = { data: null, loaded: false, busy: false, err: '', installing: '' };
    X.modal = PDC.modal(t('gui.settings', null, 'Settings'), h('div', { class: 'tip', text: t('common.loading', null, 'Loading\u2026') }), [{ label: t('common.close', null, 'Close') }], { wide: true });
    if (X.modal && X.modal.box) X.modal.box.classList.add('settings-modal');
    X.body = X.modal.body;
    PDC.api('/api/settings').then(function (d) { X.data = d; pickDefaults(); render(); });
  };

  PDC.rerenderSettings = function () {
    if (!X || !X.data || !X.body || !document.body.contains(X.body)) return;
    if (X.modal && X.modal.el) {
      var titleEl = X.modal.el.querySelector('.modal-head h3, .modal-head b, header h3');
      if (titleEl) titleEl.textContent = t('gui.settings', null, 'Settings');
    }
    render();
  };

  // A status poll can land while the Settings modal is open. Replace only the
  // server snapshot: X.pending is deliberately left untouched so live card
  // metadata can never discard edits the user has not saved.
  PDC.syncSettingsFromState = function (status) {
    if (!X || !X.data || !X.body || !document.body.contains(X.body) ||
        !status) return;
    var cal = status.calibration || {};
    var fingerprint = JSON.stringify(Object.keys(cal).sort().map(function (name) {
      var item = cal[name] || {};
      return [name, item.calibrated_at || '', Number(item.card_score || 0),
        !!item.calibrated_stale];
    }));
    var job = status.job && status.job.kind === 'calibrate'
      ? String(status.job.id || '') + ':' + String(status.job.title || '') : '';
    var changed = liveCalFingerprint !== null &&
      fingerprint !== liveCalFingerprint;
    var finished = !!liveCalJob && !job;
    var jobChanged = job !== liveCalJob;
    liveCalFingerprint = fingerprint;
    liveCalJob = job;
    // Keep the current progress signal visible immediately, even while the
    // authoritative settings payload is being fetched.
    X.data.calibration = cal;
    if (changed || finished) refreshSettingsSnapshot();
    else if (jobChanged) PDC.rerenderSettings();
  };

  function refreshSettingsSnapshot() {
    if (liveSettingsBusy) { liveSettingsAgain = true; return; }
    if (!X || !X.body || !document.body.contains(X.body)) return;
    var instance = X;
    liveSettingsBusy = true;
    PDC.api('/api/settings').then(function (data) {
      if (X !== instance || !X.body || !document.body.contains(X.body)) return;
      X.data = data;
      // Do not call pickDefaults or clear X.pending here: a state refresh is
      // metadata synchronization, not a navigation or a user-initiated write.
      PDC.rerenderSettings();
    }).catch(function () {}).finally(function () {
      liveSettingsBusy = false;
      if (liveSettingsAgain) {
        liveSettingsAgain = false;
        refreshSettingsSnapshot();
      }
    });
  }

  function file() { return X.data[X.which]; }
  function schemaItem(name) { return X.data.schema.filter(function (s) { return s.name === name; })[0]; }
  function pickDefaults() {
    var f = file(), names = Object.keys(f.profiles || {});
    if (!X.profile || names.indexOf(X.profile) < 0) X.profile = names.indexOf(X.data.active_profile) >= 0 ? X.data.active_profile : (names[0] || '');
    if (!X.target) X.target = '';
  }

  function save(payload, url, okMsg) {
    return PDC.api(url, payload).then(function (j) {
      if (!j.ok) { PDC.toast(j.detail || 'could not save', true); return j; }
      X.data = j; X.pending = {};
      if (PDC.S && PDC.S.status) {
        if (typeof j.persona_pack === 'string') PDC.S.status.persona_pack = j.persona_pack;
        else if (j.resolved && j.resolved.persona_pack) PDC.S.status.persona_pack = j.resolved.persona_pack.value || 'default';
        if (Array.isArray(j.persona_packs)) PDC.S.status.persona_packs = j.persona_packs;
        if (j.persona_labels && typeof j.persona_labels === 'object') PDC.S.status.persona_labels = j.persona_labels;
        if (typeof j.picard_mode === 'boolean') PDC.S.status.picard_mode = j.picard_mode;
        else if (j.resolved && j.resolved.picard_mode) PDC.S.status.picard_mode = !!j.resolved.picard_mode.value;
        if (typeof j.show_update_reminder === 'boolean') PDC.S.status.show_update_reminder = j.show_update_reminder;
        else if (j.resolved && j.resolved.show_update_reminder) PDC.S.status.show_update_reminder = !!j.resolved.show_update_reminder.value;
      }
      pickDefaults(); render();
      PDC.toast(okMsg || 'Saved.' + (j.reload_pending ? ' Applies after the running job.' : ''));
      try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
      PDC.refreshState();
      return j;
    });
  }

  // ----- typed controls ----------------------------------------------------------
  // `value === undefined` means "not set here" (inherit). onchange(newValue|null)
  // The "(inherit)" option only exists when the caller passes an
  // `inheritLabel` — that is, while editing a PROFILE override. Universal
  // settings are the top-level user config (nothing above them to inherit
  // from), so they render concrete values only: booleans as on/off, enums as
  // their real choices. Clearing a universal key still removes it, restoring
  // the built-in default.
  function control(item, value, onchange, placeholder, inheritLabel) {
    var t = item.type, el;
    if (item.name === 'scout_profile' || item.name === 'architect_provider') {
      // Scout/architect routing and the hybrid Stage-1 planner: pick a
      // profile by name. The server-side schema is cached across projects,
      // so the profile choices are read here from the settings payload.
      var names = [];
      ['user', 'project'].forEach(function (k) {
        var pf = (X.data && X.data[k] && X.data[k].profiles) || {};
        Object.keys(pf).forEach(function (n) { if (names.indexOf(n) < 0) names.push(n); });
      });
      if (value && names.indexOf(value) < 0) names.push(value);
      var noneLabel = item.name === 'architect_provider'
        ? 'None (single-model runs)' : 'None (use active profile)';
      var sopts = [['', noneLabel]]
        .concat(names.map(function (n) { return [n, n]; }));
      if (inheritLabel) sopts = [['__inherit__', inheritLabel]].concat(sopts);
      el = h('select', {}, sopts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      el.value = (value === undefined || value === null)
        ? (inheritLabel ? '__inherit__' : '') : String(value);
      el.addEventListener('change', function () {
        onchange(el.value === '__inherit__' ? null : el.value);
      });
      return el;
    }
    if (item.name === 'specialties') {
      // Specialty routing tags: toggle the canonical pills, type a custom
      // slug. No tags selected -> null drops the key, so the model card
      // detects them again (an explicit list always beats the card).
      var canon = (X.data && X.data.specialty_tags) || [];
      var sel = (value === undefined || value === null) ? [] : (value || []).slice();
      var wrap = h('div', { class: 'spec-tags' });
      function emit() { onchange(sel.length ? sel.slice() : null); }
      function pill(tag, label) {
        var b = h('button', { type: 'button', title: tag,
          class: 'spec-pill' + (sel.indexOf(tag) >= 0 ? ' on' : ''), text: label });
        b.addEventListener('click', function () {
          var i = sel.indexOf(tag);
          if (i >= 0) sel.splice(i, 1); else sel.push(tag);
          b.classList.toggle('on', i < 0);
          emit();
        });
        return b;
      }
      canon.forEach(function (t) { wrap.appendChild(pill(t.tag, t.label)); });
      sel.forEach(function (t) {
        if (!canon.some(function (c) { return c.tag === t; })) wrap.appendChild(pill(t, t));
      });
      var custom = h('input', { type: 'text', class: 'small', spellcheck: false,
        placeholder: 'custom tag \u2014 lowercase slug, then Enter' });
      custom.addEventListener('keydown', function (ev) {
        if (ev.key !== 'Enter') return;
        ev.preventDefault();
        var t = custom.value.trim().toLowerCase().replace(/\s+/g, '_');
        if (!t) return;
        if (!/^[a-z0-9_-]+$/.test(t)) { PDC.toast('Tags use lowercase letters, digits, - and _', true); return; }
        if (sel.indexOf(t) < 0) { sel.push(t); wrap.appendChild(pill(t, t)); emit(); }
        custom.value = '';
      });
      var out = h('div', {}, wrap, h('div', { style: 'margin-top:6px' }, custom));
      if (inheritLabel) {
        var hint = ((X.data && X.data.specialty_hints) || {})[X.profile];
        var det = (hint && hint.detected) || [];
        out.appendChild(h('div', { class: 'help',
          text: det.length ? 'Card-detected: ' + det.join(', ') + ' \u2014 applies while no tags are set here.'
                           : 'No tags set: the model card (or the model name) decides.' }));
      }
      return out;
    }
    if (item.name === 'thinking_level' && inheritLabel) {
      var tspec = profileThinkingSpec();
      if (tspec && (tspec.mode === 'none' || !(tspec.options || []).length)) {
        var naTitle = t('gui.thinking.na_title', null, 'Thinking controls are not available for this model (mode: none).');
        el = h('select', { disabled: true, title: naTitle, 'aria-label': 'thinking_level' },
          [h('option', { value: '__na__', text: t('gui.thinking.na', null, 'N/A') + ' (non-thinking)' })]);
        return el;
      }
      var allowed = (tspec && Array.isArray(tspec.options) && tspec.options.length)
        ? tspec.options.slice() : (item.choices || []).slice();
      var topts = [['__inherit__', inheritLabel]].concat(
        allowed.map(function (c) { return [c, thinkingLabel(c)]; }));
      el = h('select', { title: (tspec && tspec.ui_hint) ? tspec.ui_hint : null },
        topts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      var tunset = value === undefined || value === null;
      if (tunset) {
        el.value = '__inherit__';
      } else if (allowed.indexOf(value) >= 0) {
        el.value = value;
      } else {
        el.value = '__inherit__';
      }
      el.addEventListener('change', function () {
        onchange(el.value === '__inherit__' ? null : el.value);
      });
      return el;
    }
    if (t === 'bool' || item.choices) {
      var opts = t === 'bool' ? [['true', 'on'], ['false', 'off']]
        : item.choices.map(function (c) {
            var lbl = (item.name === 'thinking_level' || item.name === 'max_thinking_level')
              ? thinkingLabel(c) : (c === '' ? '(none)' : c);
            return [c, lbl];
          });
      if (inheritLabel) opts = [['__inherit__', inheritLabel]].concat(opts);
      el = h('select', {}, opts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      var unset = value === undefined || value === null;
      // without an inherit option, a genuinely unset optional (fewshot_steps,
      // edit_style, …) shows no preselection until the user picks one
      el.value = unset ? (inheritLabel ? '__inherit__' : '\u0000')
                       : (t === 'bool' ? String(value) : value);
      el.addEventListener('change', function () {
        var v = el.value;
        if (v === '__inherit__') onchange(null);
        else if (v !== '\u0000') onchange(t === 'bool' ? v === 'true' : v);
      });
      return el;
    }
    if (t === 'table') return h('span', { class: 'muted small-text', text: 'edit in the Raw file tab' });
    var shown = value === undefined ? '' : (t === 'list' ? (value || []).join(', ') : String(value));
    el = h('input', { type: item.secret ? 'password' : (t === 'int' || t === 'float' ? 'number' : 'text'), value: shown,
      placeholder: placeholder || '', step: t === 'float' ? 'any' : null, autocomplete: 'off', spellcheck: false });
    el.addEventListener('input', function () {
      var raw = el.value;
      if (raw === '' && !item.secret) { onchange(null); return; }
      if (raw === '') { onchange(undefined); return; }
      if (t === 'int') onchange(parseInt(raw, 10));
      else if (t === 'float') onchange(parseFloat(raw));
      else if (t === 'list') onchange(raw.split(',').map(function (s) { return s.trim(); }).filter(Boolean));
      else onchange(raw);
    });
    return el;
  }
  // Card choice active for the currently selected profile when left unset in
  // `[profiles.<name>]`, matching `modelcard.apply()`'s runtime precedence:
  // `temperature` and `temperature_answer` override even a `[universal]` value
  // (only an explicit per-profile key beats them); other card choices apply
  // when `[universal]` leaves the key unset.
  function calibratedChoice(name) {
    var prof = (X.tab === 'profiles') ? X.profile
      : (X.tab === 'all' ? X.target : '');
    if (!prof) return null;
    var cal = ((X.data && X.data.calibration) || {})[prof];
    if (!cal || !cal.calibrated || cal.is_hosted || cal.is_image_model) return null;
    var ch = cal.card_choices || {};
    if (!(name in ch) || ch[name] === undefined || ch[name] === null) return null;
    var overridesGlobal = (name === 'temperature' || name === 'temperature_answer');
    var g = (file().settings || {})[name];
    if (!overridesGlobal && g !== undefined) return null;
    var fam = ch.arch_family ? ': ' + ch.arch_family : '';
    return { value: ch[name], label: 'calibrated' + fam };
  }
  function placeholderFor(item) {
    if (item.secret) {
      // A secret lives either in the selected profile or, for the universal
      // layer, in the file's top-level settings (settings_secret_set).
      var prof = (X.tab === 'profiles') ? X.profile
        : (X.tab === 'all' ? X.target : '');
      var secretSet = prof
        ? (((file().profiles || {})[prof] || {})._secret_set || [])
        : (file().settings_secret_set || []);
      return secretSet.indexOf(item.name) >= 0 ? '\u2022\u2022\u2022\u2022 set \u2014 leave blank to keep' : '';
    }
    var cal = calibratedChoice(item.name);
    if (cal) {
      var cv = Array.isArray(cal.value) ? cal.value.join(', ') : String(cal.value);
      return cv + '  (' + cal.label + ')';
    }
    // what applies when this layer says nothing: the file's global value,
    // else the open project's resolved value, else the built-in default
    var g = (file().settings || {})[item.name], r = X.data.resolved[item.name], v, tag = '';
    if (g !== undefined) { v = g; tag = '  (global)'; }
    else if (r && r.source !== 'default') { v = r.value; tag = '  (' + r.source.replace(/\s*\(.*$/, '') + ')'; }
    else { v = item.default; tag = '  (default)'; }
    if (v === '' || v == null) return 'default';
    return (Array.isArray(v) ? v.join(', ') : String(v)) + tag;
  }
  // Whether a secret is currently stored at the given scope: a profile target
  // reads its _secret_set, the universal layer reads settings_secret_set.
  function secretSetHere(name, target) {
    if (target) {
      return (((file().profiles || {})[target] || {})._secret_set || []).indexOf(name) >= 0;
    }
    return (file().settings_secret_set || []).indexOf(name) >= 0;
  }
  // The concrete value that applies when the file's own layer says nothing:
  // the value written in the file, else the effective resolved one (always a
  // concrete value — the payload falls back to the Config() defaults), else
  // the schema default. Universal settings render this, never "(inherit)".
  function universalValue(item) {
    var g = (file().settings || {})[item.name];
    if (g !== undefined) return g;
    var r = X.data.resolved[item.name];
    if (r && r.value !== undefined && r.value !== null) return r.value;
    return item.default === null ? undefined : item.default;
  }
  // What the profile picker shows for the inherit option, so the user can
  // see which calibrated or universal value the profile takes when left unset.
  function inheritLabel(item) {
    var cal = calibratedChoice(item.name);
    if (cal) {
      var cv = item.type === 'bool' ? (cal.value ? 'on' : 'off')
        : (Array.isArray(cal.value) ? cal.value.join(', ') : String(cal.value));
      return '(inherit \u2014 ' + cal.label + ': ' + cv + ')';
    }
    var v = universalValue(item);
    if (item.type === 'bool') v = v ? 'on' : 'off';
    else if (v === undefined || v === null) v = '';
    var s = Array.isArray(v) ? v.join(', ') : String(v);
    return '(inherit \u2014 universal: ' + (s === '' ? 'unset' : s) + ')';
  }

  // ----- render ---------------------------------------------------------------------
  function render() {
    var d = X.data, f = file();
    var body = PDC.clear(X.body);
    var which = h('div', { class: 'row', style: 'margin-bottom:10px' },
      h('b', { text: t('settings.editing', null, 'Editing:') }),
      radio('user', t('settings.user_config', null, 'User config')), radio('project', t('settings.project_config', null, 'This project (.pedacito.toml)'), !d.project_open),
      h('span', { class: 'mono muted small-text grow', text: f.available ? f.path : '' }));
    body.appendChild(which);
    if (!f.available) { body.appendChild(h('div', { class: 'note-box', text: f.error })); return; }
    if (X.which === 'user' && !f.exists) { body.appendChild(wizard()); return; }
    if (X.which === 'project' && !f.exists) {
      body.appendChild(h('div', { class: 'note-box', text: t('settings.no_project_config', null, 'This project has no config file yet. Saving a setting creates .pedacito.toml in the project root (it layers on top of your user config).') }));
    }
    if (f.error) body.appendChild(h('div', { class: 'note-box err', text: f.error }));
    if (X.which === 'project' && f.exists && f.trusted === false) {
      var trustLbl = t('settings.review_trust', null, 'Review & trust\u2026');
      body.appendChild(h('div', { class: 'note-box' },
        t('settings.untrusted_project', { fields: f.exec_fields.join(', ') }, 'This project config is not trusted yet, so its execution settings (' + f.exec_fields.join(', ') + ') are ignored until you approve it. '),
        h('button', { class: 'small', text: picardText(trustLbl), title: picardTitle(trustLbl) || null, onclick: trust })));
    }
    var tabs = h('div', { class: 'stabs' });
    [['discovery', t('settings.tab.discovery', null, 'Model discovery')],
     ['profiles', t('settings.tab.profiles', null, 'Profiles')],
     ['all', t('settings.tab.all', null, 'All settings')],
     ['autotune', t('settings.tab.autotune', null, 'Auto-Tune')],
     ['credentials', t('settings.tab.credentials', null, 'API Keys')],
     ['mcp', t('settings.tab.mcp', null, 'MCP Servers')],
     ['updates', t('settings.tab.updates', null, 'Updates')],
     ['raw', t('settings.tab.raw', null, 'Raw file / reset')]].forEach(function (tb) {
      tabs.appendChild(h('button', { class: X.tab === tb[0] ? 'on' : '', text: tb[1], onclick: function () { X.tab = tb[0]; X.pending = {}; render(); } }));
    });
    body.appendChild(tabs);
    var LANG_NAMES = {
      en: 'English (en)', es: 'Espa\u00f1ol (es)', fr: 'Fran\u00e7ais (fr)',
      de: 'Deutsch (de)', 'pt-br': 'Portugu\u00eas (BR) (pt-br)',
      ja: '\u65e5\u672c\u8a9e (ja)', zh: '\u4e2d\u6587 (zh)'
    };
    var langCodes = (PDC.supportedLangs && PDC.supportedLangs.length)
      ? PDC.supportedLangs : ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh'];
    var langSel = h('select', { class: 'small', title: t('settings.language_hint', null, 'Choose the language for menus and messages.') },
      langCodes.map(function (code) {
        return h('option', { value: code, text: LANG_NAMES[code] || code });
      }));
    langSel.value = langCodes.indexOf(PDC.lang) >= 0 ? PDC.lang : 'en';
    langSel.addEventListener('change', function () {
      if (PDC.setLang) PDC.setLang(langSel.value, true);
    });
    var replyVal = (d.resolved && d.resolved.llm_reply_language && d.resolved.llm_reply_language.value) || 'match_ui';
    var replySel = h('select', { class: 'small', title: t('settings.llm_reply_language_hint', null, 'Language the model writes its prose explanations in.') },
      h('option', { value: 'match_ui', text: t('settings.reply_lang.match_ui', null, 'Match UI (match_ui)') }),
      h('option', { value: 'auto', text: t('settings.reply_lang.auto', null, 'Auto (auto)') }),
      h('option', { value: 'en', text: 'English (en)' }),
      h('option', { value: 'es', text: 'Espa\u00f1ol (es)' }));
    replySel.value = replyVal;
    replySel.addEventListener('change', function () {
      save({ file: 'user', profile: null, changes: { llm_reply_language: replySel.value }, removes: [] }, '/api/settings/set');
    });
    var personaPacks = Array.isArray(d.persona_packs) ? d.persona_packs : [];
    var personaVal = (d.resolved && d.resolved.persona_pack && d.resolved.persona_pack.value) || d.persona_pack || 'default';
    if (personaVal === 'default' && ((d.resolved && d.resolved.picard_mode && d.resolved.picard_mode.value) || d.picard_mode)) {
      personaVal = 'the_captain';
    }
    var personaOpts = [h('option', { value: 'default', text: t('settings.persona_pack.default', null, 'Default (Standard)') })];
    var knownPackIds = { 'default': true };
    personaPacks.forEach(function (p) {
      if (!p || !p.id) return;
      knownPackIds[p.id] = true;
      var label = p.name || p.id;
      if (p.source === 'user') label += ' (user)';
      personaOpts.push(h('option', { value: p.id, text: label, title: p.tagline || '' }));
    });
    if (personaVal && !knownPackIds[personaVal]) {
      personaOpts.push(h('option', { value: personaVal, text: personaVal }));
    }
    var personaSel = h('select', { class: 'small', 'data-setting': 'persona_pack',
      title: t('settings.persona_pack_hint', null, 'Stylistic Persona Pack: frames UI action labels, TUI cues, briefings, debriefs, and a concise prompt tone without weakening safety or permissions.') },
      personaOpts);
    personaSel.value = personaVal;
    personaSel.addEventListener('change', function () {
      var val = personaSel.value || 'default';
      var chosen = personaPacks.filter(function (p) { return p && p.id === val; })[0] || null;
      if (PDC.S && PDC.S.status) {
        PDC.S.status.persona_pack = val;
        PDC.S.status.picard_mode = (val === 'the_captain');
        PDC.S.status.persona_labels = (chosen && chosen.labels) ? chosen.labels : {};
      }
      var msg = val === 'default'
        ? t('settings.persona_pack.off', null, 'Persona: Default (Standard)')
        : t('settings.persona_pack.set', { name: (chosen && chosen.name) || val }, 'Persona: ' + ((chosen && chosen.name) || val));
      save({ file: 'user', profile: null, changes: { persona_pack: val, picard_mode: val === 'the_captain' }, removes: [] }, '/api/settings/set', msg);
    });
    var hcVal = !!((d.resolved && d.resolved.gui_high_contrast && d.resolved.gui_high_contrast.value) || (PDC.S && PDC.S.status && PDC.S.status.gui_high_contrast));
    var hcChk = h('input', { type: 'checkbox', checked: hcVal,
      onchange: function (e) {
        var on = !!e.target.checked;
        if (!PDC.setHighContrast) return;
        PDC.setHighContrast(on).then(function (j) {
          if (!j || !j.ok) { hcChk.checked = !on; if (PDC.toast) PDC.toast(t('settings.high_contrast_failed', null, 'Could not change high contrast.'), true); return; }
          if (PDC.toast) PDC.toast(on ? t('settings.high_contrast_on', null, 'High contrast on: WCAG AAA for every theme.') : t('settings.high_contrast_off', null, 'High contrast off.'));
        });
      } });
    body.appendChild(h('div', { class: 'row small-text', style: 'margin:0 0 10px;gap:8px;flex-wrap:wrap' },
      h('span', { class: 'muted', text: t('settings.language', null, 'Interface language') + ':' }), langSel,
      h('span', { class: 'muted', text: t('settings.llm_reply_language', null, 'Model reply language') + ':' }), replySel,
      h('span', { class: 'muted', text: t('settings.persona_pack', null, 'Persona') + ':' }), personaSel,
      h('label', { class: 'chk', title: t('settings.high_contrast_hint', null, 'WCAG AAA contrast for any theme: text 7:1, borders 3:1, crisp focus rings. Also applies in the TUI.') },
        hcChk, ' ', t('settings.high_contrast', null, 'High contrast (WCAG AAA)')),
      h('span', { class: 'muted', style: 'margin-left:auto', text: t('settings.quick_links', null, 'Quick links:') }),
      h('button', { class: 'ghost small', text: t('gui.menu.skills', null, 'Skills library & creator\u2026'),
        title: t('gui.menu.skills_title', null, 'browse built-in, user and project skills; write or auto-draft custom ones'),
        onclick: function () { if (PDC.skillsDialog) PDC.skillsDialog(); } })));
    if (X.tab === 'discovery') body.appendChild(discoveryTab());
    else if (X.tab === 'profiles') body.appendChild(profilesTab());
    else if (X.tab === 'all') body.appendChild(allTab());
    else if (X.tab === 'autotune') body.appendChild(autotuneTab());
    else if (X.tab === 'credentials') body.appendChild(credentialsTab());
    else if (X.tab === 'mcp') body.appendChild(mcpTab());
    else if (X.tab === 'updates') body.appendChild(updatesTab());
    else body.appendChild(rawTab());
    // Project links live below every tab and stay interface furniture: they
    // are never part of a task prompt or sent to a model.
    body.appendChild(h('div', { class: 'muted small-text', style: 'margin-top:14px' },
      h('span', { text: 'Web: ' }),
      h('a', { href: 'https://www.pedacito.dev', target: '_blank', rel: 'noopener',
        style: 'color:inherit', text: 'pedacito.dev' }),
      h('span', { text: ' \u00b7 Contact: ' }),
      h('a', { href: 'mailto:contact@pedacito.dev', style: 'color:inherit',
        text: 'contact@pedacito.dev' })));
  }
  function radio(which, label, disabled) {
    return h('label', { class: 'chk' }, h('input', { type: 'radio', name: 'which', checked: X.which === which, disabled: !!disabled,
      onchange: function () { X.which = which; X.pending = {}; X.profile = ''; X.target = ''; pickDefaults(); render(); } }), label);
  }
  function trust() {
    var f = file();
    PDC.confirm('Trust ' + f.path + '?\n\nIt will be allowed to set: ' + f.exec_fields.join(', ') + '. These can run commands, so only trust a file you have read. Trust lapses if the file changes.', 'Trust it').then(function (ok) {
      if (ok) save({ file: 'project' }, '/api/settings/trust', 'Trusted.');
    });
  }

  // ----- first-run wizard ------------------------------------------------------------
  // GUI-01: a two-tab wizard so hosted-provider users are never locked out of
  // first-run onboarding behind a fake local-server form.
  var WIZ = { tab: 'local' };
  function wizard() {
    var box = h('div', {});
    var tabs = h('div', { class: 'stabs' });
    [['local', t('settings.wizard.local', null, 'Local Model Server')],
     ['hosted', t('settings.wizard.hosted', null, 'Hosted API Provider')]].forEach(function (tb) {
      tabs.appendChild(h('button', { class: WIZ.tab === tb[0] ? 'on' : '',
        text: tb[1], onclick: function () { WIZ.tab = tb[0]; render(); } }));
    });
    box.appendChild(tabs);
    box.appendChild(h('div', { class: 'note-box', text: t('settings.wizard.intro', null, 'No config file yet \u2014 pedacito is running on built-in defaults. Pick how your model is served; everything else has a working default.') }));
    box.appendChild(WIZ.tab === 'local' ? wizardLocal() : wizardHosted());
    return box;
  }
  function wizardLocal() {
    var url = h('input', { type: 'text', value: 'http://localhost:1234/v1', class: 'grow' });
    var model = h('input', { type: 'text', value: '', class: 'grow', list: 'modelOptions', placeholder: 'model id as the server reports it' });
    var vram = h('input', { type: 'number', value: '', placeholder: 'GB of GPU VRAM' });
    var list = h('datalist', { id: 'modelOptions' });
    var found = h('div', { class: 'row', style: 'margin-top:6px' });
    var status = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
    function probe() {
      status.textContent = 'Testing\u2026';
      PDC.api('/api/settings/models', { base_url: url.value, api_key: '' }).then(function (j) {
        PDC.clear(list);
        if (!j.ok) { status.textContent = '\u2717 ' + j.error; return; }
        j.models.forEach(function (m) { list.appendChild(h('option', { value: m })); });
        if (j.models.length && !model.value) model.value = j.models[0];
        status.textContent = '\u2713 reachable \u2014 ' + j.models.length + ' model(s): ' + j.models.slice(0, 6).join(', ');
      });
    }
    function discover() {
      PDC.clear(found); found.appendChild(h('span', { class: 'muted small-text', text: 'Looking for LM Studio and Ollama\u2026' }));
      PDC.api('/api/settings/discover', {}).then(function (j) {
        PDC.clear(found);
        if (!j.servers.length) { found.appendChild(h('span', { class: 'muted small-text', text: 'No local server found; enter its URL.' })); return; }
        j.servers.forEach(function (s) {
          found.appendChild(h('button', { class: 'small', text: s.label + ' (' + s.models.length + ')', onclick: function () {
            url.value = s.base_url; PDC.clear(list); s.models.forEach(function (m) { list.appendChild(h('option', { value: m })); });
            if (s.models.length) model.value = s.models[0]; status.textContent = '';
          } }));
        });
      });
    }
    return h('div', { class: 'form' },
      h('label', { text: 'Server URL' }), h('div', { class: 'row' }, url, h('button', { text: 'Test', onclick: probe }), h('button', { text: 'Find servers', onclick: discover })),
      h('label', { text: '' }), found,
      h('label', { text: 'Model' }), h('div', { class: 'row' }, model, list),
      h('label', { text: 'vram_gb' }), vram,
      status,
      h('div', { class: 'row', style: 'margin-top:12px' }, h('button', { class: 'primary',
        text: picardText('Create config'), title: picardTitle('Create config') || null, onclick: function () {
        save({ base_url: url.value, model: model.value, vram_gb: vram.value }, '/api/settings/setup', 'Config created.');
      } })));
  }
  // Hosted first-run: preset + model + key (env or OS keyring) + test + create.
  var WHZ = { preset: '', base: '', model: '', key: '', env: '', busy: false,
              err: '', tested: false, ok: false };
  function whzPreset() {
    var ps = CLOUD.presets || [];
    for (var i = 0; i < ps.length; i++) if (ps[i].id === WHZ.preset) return ps[i];
    return null;
  }
  function whzApply() {
    var p = whzPreset();
    WHZ.key = '';
    WHZ.base = p ? p.base_url : '';
    WHZ.env = p ? p.api_key_env : '';
    WHZ.err = ''; WHZ.tested = false; WHZ.ok = false;
  }
  function whzSeed() {
    if (WHZ.preset) return;
    loadPresets();
    var p = (CLOUD.presets || [])[0];
    WHZ.preset = p ? p.id : 'custom';
    whzApply();
  }
  function whzTest() {
    if (WHZ.busy) return;
    WHZ.busy = true; WHZ.err = ''; WHZ.tested = false; WHZ.ok = false; render();
    PDC.api('/api/providers/probe', {
      preset_id: WHZ.preset, base_url: WHZ.base, api_key: WHZ.key,
      api_key_env: WHZ.env, file: 'user'
    }).then(function (j) {
      WHZ.busy = false; WHZ.tested = true;
      WHZ.ok = !!(j && j.ok);
      WHZ.err = WHZ.ok ? '' : (j && (j.error || j.detail)) || 'the provider rejected the key';
      render();
    });
  }
  function whzCreate() {
    if (WHZ.busy) return;
    WHZ.busy = true; WHZ.err = ''; render();
    var credId = (WHZ.preset === 'custom' ? 'custom' : WHZ.preset) + ':first_run';
    var base = { base_url: WHZ.base, model: WHZ.model,
                 provider: (whzPreset() || {}).provider || '',
                 api_key_env: WHZ.key ? '' : WHZ.env };
    function finish(j) {
      WHZ.busy = false;
      if (!j || !j.ok) { WHZ.err = (j && j.detail) || 'could not create the config'; render(); return; }
      X.data = j; X.pending = {}; pickDefaults(); render();
      PDC.toast('Hosted provider configured.');
      PDC.refreshState();
    }
    function create() { return PDC.api('/api/settings/setup-hosted', base); }
    if (!WHZ.key) { create().then(finish, function (e) { WHZ.busy = false; WHZ.err = (e && e.message) || 'could not create the config'; render(); }); return; }
    // Keyring path: store the key under a named slot first, then point the
    // hosted profile at that slot via api_key_ref.
    PDC.api('/api/settings/credentials', {
      id: credId, provider: (whzPreset() || {}).provider || WHZ.preset,
      label: 'First-run hosted key', billing_mode: 'payg',
      store: 'keyring', secret: WHZ.key
    }).then(function (j) {
      if (!j || !j.ok) { WHZ.busy = false; WHZ.err = (j && j.detail) || 'could not store the key'; render(); return; }
      base.api_key_ref = credId;
      create().then(finish, function (e) { WHZ.busy = false; WHZ.err = (e && e.message) || 'could not create the config'; render(); });
    }, function (e) {
      WHZ.busy = false; WHZ.err = (e && e.message) || 'could not store the key'; render();
    });
  }
  function wizardHosted() {
    whzSeed();
    var ps = CLOUD.presets || [];
    var psel = h('select', {}, ps.map(function (x) {
      return h('option', { value: x.id, text: x.label });
    }).concat([h('option', { value: 'custom', text: 'Custom OpenAI-Compatible\u2026' })]));
    psel.value = WHZ.preset;
    psel.addEventListener('change', function () { WHZ.preset = psel.value; whzApply(); render(); });
    var bIn = h('input', { type: 'text', class: 'mono', value: WHZ.base, autocomplete: 'off',
      spellcheck: false, placeholder: 'https://api.provider.com/v1' });
    bIn.addEventListener('input', function () { WHZ.base = bIn.value; });
    var mIn = h('input', { type: 'text', class: 'mono', value: WHZ.model, autocomplete: 'off',
      spellcheck: false, placeholder: 'model id' });
    mIn.addEventListener('input', function () { WHZ.model = mIn.value.trim(); });
    var kIn = h('input', { type: 'password', class: 'mono', value: WHZ.key, autocomplete: 'off',
      placeholder: 'paste the API key \u2014 or leave blank to read it from the env var' });
    kIn.addEventListener('input', function () { WHZ.key = kIn.value; });
    var eIn = h('input', { type: 'text', class: 'mono', value: WHZ.env, autocomplete: 'off',
      placeholder: 'env var holding the key, e.g. DEEPSEEK_API_KEY' });
    eIn.addEventListener('input', function () { WHZ.env = eIn.value.trim(); });
    var status = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
    if (WHZ.tested) {
      status.textContent = WHZ.ok ? '\u2713 Connected \u2014 the key works.'
        : '\u2717 ' + WHZ.err;
    }
    var box = h('div', { class: 'form' },
      h('label', { text: 'Provider' }), psel,
      h('label', { text: 'Base URL' }), bIn,
      h('label', { text: 'Model' }), mIn,
      h('label', { text: 'API key' }), kIn,
      h('label', { text: 'or env var' }), eIn,
      status,
      h('div', { class: 'row', style: 'margin-top:12px' },
        h('button', { text: WHZ.busy ? 'Testing\u2026' : 'Test connection', disabled: WHZ.busy, onclick: whzTest }),
        h('button', { class: 'primary', text: WHZ.busy ? 'Saving\u2026' : picardText('Create config'),
          title: picardTitle('Create config') || null, disabled: WHZ.busy, onclick: whzCreate })));
    return box;
  }

  // ----- model discovery, selective import, calibration -------------------------------
  // Canonical URL spelling, mirroring `discovery.normalize_url` on the server: one
  // local server is often written several ways (localhost vs 127.0.0.1, trailing
  // /v1 or slash), and each spelling would key its own checkbox and group header.
  function normUrl(u) {
    u = String(u || '').trim().replace(/\/+$/, '');
    u = u.replace(/^([a-zA-Z][a-zA-Z0-9+.\-]*:\/\/)localhost(?=[:/]|$)/i, '$1127.0.0.1');
    var auth = u.match(/^([a-zA-Z][a-zA-Z0-9+.\-]*:\/\/[^/]*)([\s\S]*)$/);
    if (auth) u = auth[1].toLowerCase() + auth[2];   // scheme+host are case-insensitive; the path is not
    var sfx = u.match(/(\/api\/v1|\/v1)$/);
    if (sfx) u = u.slice(0, -sfx[0].length).replace(/\/+$/, '');
    return u;
  }
  // Mirrors `settings_api._sanitize_profile_name`: version dots (and : @ space)
  // become _, names lower-case, separator runs collapse and trim, a -gguf tail
  // drops, max 32 chars. A '/' is left in place on purpose: that is a name a
  // human typed, and the import check should refuse it rather than guess.
  function sanitizeName(s) {
    s = String(s || '').trim().toLowerCase().replace(/[^a-z0-9_\-\/]+/g, '_');
    s = s.replace(/([-_]){2,}/g, '$1');
    s = s.replace(/^[-_]+|[-_]+$/g, '');
    while (s.length > 4 && /[-_]gguf$/.test(s)) s = s.replace(/[-_]gguf$/, '').replace(/^[-_]+|[-_]+$/g, '');
    if (s.length > 32) s = s.slice(0, 32).replace(/[-_]+$/, '');
    return s;
  }
  // ----- hosted provider dialog: connect & verify, then model-named import ----
  // Pedacito stays local-first: a hosted key is only trusted after it has been
  // used from this machine. Step A POSTs /api/providers/probe (one live GET to
  // the provider's own /models endpoint); step B ticks the models that came
  // back and imports each as a profile NAMED AFTER THE MODEL (`deepseek_chat`,
  // `gemini_2_5_flash`) — never after the vendor. A failed key still offers
  // the curated preset list, so the dialog works while the key gets fixed.
  function hcPreset() {
    var ps = CLOUD.presets || [];
    for (var i = 0; i < ps.length; i++) if (ps[i].id === HC.preset) return ps[i];
    return null;                        // 'custom' — any OpenAI-compatible URL
  }
  function hcApplyPreset() {           // a provider switch starts a fresh connect
    var p = hcPreset();
    // SEC-01: a provider switch must never carry the previous provider's key.
    HC.key = '';
    HC.err = ''; HC.probed = false; HC.verified = false; HC.models = [];
    HC.pick = {}; HC.name = {}; HC.def = ''; HC.search = '';
    HC.base = p ? p.base_url : '';     // editable: regional endpoints and proxies
    HC.env = p ? p.api_key_env : '';
  }
  function hcSeed() {
    if (HC.preset) return;             // the session keeps its last provider
    var p = (CLOUD.presets || [])[0];
    HC.preset = p ? p.id : 'custom';
    hcApplyPreset();
  }
  function loadPresets() {
    if (CLOUD.fetched) return;
    CLOUD.fetched = true;                     // one attempt per session; the
    PDC.api('/api/providers/presets').then(function (j) {   // fallback is live
      // Accept every sane shape: a bare array, {presets: [...]}, or the
      // {providers: [...]} spelling. No `ok` gate: a missing flag must not
      // throw away a perfectly good catalog. An empty answer keeps the fallback.
      var list = Array.isArray(j) ? j : ((j && (j.presets || j.providers)) || []);
      if (!list.length) return;
      CLOUD.presets = list;
    }, function () {});                       // unreachable route: fallback stands
  }
  function hcVisible() {              // rows matching the step-B filter box
    var flt = String(HC.search || '').trim().toLowerCase();
    return HC.models.filter(function (m) {
      return !flt || String(m.id).toLowerCase().indexOf(flt) >= 0;
    });
  }
  function hcPicked() {
    return HC.models.filter(function (m) { return HC.pick[m.id] && !m.already_imported; });
  }
  function hcSetPicks(on) {
    hcVisible().forEach(function (m) { if (!m.already_imported) HC.pick[m.id] = on; });
    if (HC.def && !HC.pick[HC.def]) HC.def = '';
    if (on && !HC.def) { var first = hcPicked()[0]; if (first) HC.def = first.id; }
    hcRenderRows();
  }
  function hcProbe() {
    if (HC.busy) return;
    if (!String(HC.base || '').trim()) {
      HC.err = 'Give the provider base URL first.'; hcRender(); return;
    }
    HC.busy = true; HC.err = ''; hcRender();
    PDC.api('/api/providers/probe', {
      preset_id: HC.preset, base_url: String(HC.base).trim(),
      api_key: HC.key, api_key_env: HC.env, file: 'user'
    }).then(function (j) {
      HC.busy = false;
      if (j._status === 400) {        // the server refused the request itself
        HC.err = j.detail || 'the GUI server refused the probe'; hcRender(); return;
      }
      HC.probed = true;
      HC.verified = !!j.ok;           // false: the list below is the curated one
      HC.err = j.ok ? '' : (j.error || j.detail || 'the provider rejected the key');
      HC.models = (j.models || []).map(function (m) {
        if (typeof m === 'string') {
          return { id: m, suggested_profile_name: sanitizeName(m.split('/').pop()) };
        }
        return m;
      });
      HC.pick = {}; HC.name = {}; HC.def = '';
      HC.models.forEach(function (m) {
        HC.pick[m.id] = !m.already_imported;
        HC.name[m.id] = m.suggested_profile_name
          || sanitizeName(String(m.id).split('/').pop());
      });
      var first = hcPicked()[0];
      if (first) HC.def = first.id;   // the first ticked model is the default
      hcRender();
    });
  }
  function hcRefreshCatalog() {
    if (HC.refreshing) return;
    HC.refreshing = true; hcRender();
    PDC.api('/api/providers/refresh', {}).then(function (j) {
      HC.refreshing = false;
      if (!j || j.ok === false) {
        PDC.toast((j && (j.error || j.detail)) || t('settings.hosted.refresh_failed', null, 'Could not refresh the provider catalog.'), true);
        hcRender(); return;
      }
      PDC.toast(t('settings.hosted.refreshed', null, 'Provider catalog refreshed.'));
      hcRender();
    }, function () {
      HC.refreshing = false;
      PDC.toast(t('settings.hosted.refresh_failed', null, 'Could not refresh the provider catalog.'), true);
      hcRender();
    });
  }
  function hcImport() {
    if (HC.importing) return;
    var sel = hcPicked();
    if (!sel.length) return;
    var list = sel.map(function (m) {
      return { model: m.id,
               profile_name: HC.name[m.id] || m.suggested_profile_name || '',
               context_tokens: m.context_tokens || 0,
               set_default: HC.def === m.id };
    });
    var bad = list.filter(function (m) { return !/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(m.profile_name); });
    if (bad.length) { PDC.toast('Profile names may use letters, digits, - and _: ' + bad.map(function (m) { return '"' + m.profile_name + '"'; }).join(', '), true); return; }
    HC.importing = true; hcRenderRows();
    PDC.api('/api/providers/import', {
      preset_id: HC.preset, base_url: String(HC.base).trim(),
      api_key: HC.key, api_key_env: HC.env, file: 'user',
      models: list
    }).then(function (j) {
      HC.importing = false;
      // SEC-01: the dialog is finished -- drop the key so a later provider
      // can never receive this one's credential.
      HC.key = '';
      if (!j.ok) {
        HC.err = 'Import failed: ' + (j.detail || 'bad response');
        hcRender(); PDC.toast(HC.err, true); return;
      }
      var done = {};
      (j.imported || []).concat(j.skipped || []).forEach(function (nm) { done[nm] = 1; });
      HC.models.forEach(function (m) {
        if (done[HC.name[m.id] || m.suggested_profile_name]) {
          m.already_imported = true; HC.pick[m.id] = false;
          if (HC.def === m.id) HC.def = '';
        }
      });
      if (X) { X.data = j; X.pending = {}; pickDefaults(); render(); }
      PDC.toast((j.imported || []).length + ' model-named profile(s) added'
        + ((j.skipped || []).length ? ', ' + j.skipped.length + ' already there' : '')
        + (j.default_profile ? '; default is "' + j.default_profile + '"' : ''));
      PDC.refreshState();
      hcRenderRows();
    });
  }
  function hcRenderRows() {              // rebuild only the model list: the
    if (!HC.rows) return;                // filter box keeps focus and state
    var box = PDC.clear(HC.rows);
    var head = h('tr', {}, h('th', { text: 'import' }), h('th', { text: 'default' }),
      h('th', { text: 'profile name' }), h('th', { text: 'model' }),
      h('th', { text: t('settings.hosted.col_ctx', null, 'ctx') }),
      h('th', { text: t('settings.hosted.col_price', null, '$/Mtok (in/out)') }),
      h('th', { text: '' }));
    var tbody = h('tbody', {});
    hcVisible().forEach(function (m) {
      var nm = HC.name[m.id] === undefined
        ? (m.suggested_profile_name || sanitizeName(String(m.id).split('/').pop()))
        : HC.name[m.id];
      var name = h('input', { type: 'text', class: 'mono', value: nm, disabled: !!m.already_imported,
        autocomplete: 'off', spellcheck: false });
      name.addEventListener('input', function () {
        var fixed = sanitizeName(name.value);
        if (fixed !== name.value) name.value = fixed;   // "3.8" → "3_8" as you type
        HC.name[m.id] = name.value;
      });
      var cb = h('input', { type: 'checkbox', checked: !!HC.pick[m.id], disabled: !!m.already_imported,
        onchange: function (e) { HC.pick[m.id] = e.target.checked; if (!e.target.checked && HC.def === m.id) HC.def = ''; hcRenderRows(); } });
      var rd = h('input', { type: 'radio', name: 'hcdefault', checked: HC.def === m.id, disabled: !!m.already_imported,
        onchange: function () { HC.def = m.id; if (!HC.pick[m.id]) HC.pick[m.id] = true; hcRenderRows(); } });
      var ctx = parseInt(m.context_tokens, 10) || 0;
      tbody.appendChild(h('tr', { class: m.already_imported ? 'imp' : '' },
        h('td', {}, cb), h('td', {}, rd), h('td', {}, name),
        h('td', { class: 'mono small-text', text: m.id, title: m.id }),
        h('td', { class: 'small-text', text: fmtCtx(ctx),
          title: ctx ? PDC.fmtInt(ctx) + ' tokens' : 'context window not reported' }),
        h('td', { class: 'small-text mono', text: fmtPricePair(m),
          title: t('settings.hosted.price_title', null, 'estimated USD per million tokens (input / output)') }),
        h('td', {}, m.already_imported ? h('span', { class: 'tag', text: 'already imported' }) : null)));
    });
    box.appendChild(h('div', { class: 'hp-models' },
      h('table', { class: 'scan-table' }, h('thead', {}, head), tbody)));
    var n = hcPicked().length;
    box.appendChild(h('div', { class: 'hp-foot' },
      h('button', { class: 'primary', text: HC.importing ? 'Importing\u2026' : 'Import Selected (' + n + ')',
        disabled: !n || HC.importing, onclick: hcImport }),
      h('span', { class: 'muted small-text grow',
        text: 'one profile per model, named after the model (the radio picks the default); an existing name gets \u201c_2\u201d' })));
  }
  function hcRender() {
    if (!HC.body) return;
    var box = PDC.clear(HC.body);
    HC.rows = null;
    // Step A: connect & verify — the key is tried live, nothing is saved yet.
    var psel = h('select', {}, (CLOUD.presets || []).map(function (x) {
      return h('option', { value: x.id, text: x.label });
    }).concat([h('option', { value: 'custom', text: 'Custom OpenAI-Compatible\u2026' })]));
    psel.value = HC.preset;
    psel.addEventListener('change', function () {
      HC.preset = psel.value; hcApplyPreset(); hcRender();
    });
    var bIn = h('input', { type: 'text', class: 'mono', value: HC.base, autocomplete: 'off',
      spellcheck: false, placeholder: 'https://api.provider.com/v1' });
    bIn.addEventListener('input', function () { HC.base = bIn.value; });
    var kIn = h('input', { type: 'password', class: 'mono', value: HC.key, autocomplete: 'off',
      placeholder: 'paste the API key \u2014 or leave blank to read it from the env var' });
    kIn.addEventListener('input', function () { HC.key = kIn.value; });
    var eIn = h('input', { type: 'text', class: 'mono', value: HC.env, autocomplete: 'off',
      placeholder: 'env var holding the key, e.g. DEEPSEEK_API_KEY' });
    eIn.addEventListener('input', function () { HC.env = eIn.value.trim(); });
    box.appendChild(h('div', { class: 'form hp-form' },
      h('label', { text: 'Provider' }), psel,
      h('label', { text: 'Base URL' }), bIn,
      h('label', { text: 'API key' }), kIn,
      h('label', { text: 'or env var' }), eIn));
    box.appendChild(h('div', { class: 'hp-foot' },
      h('button', { class: 'primary', text: HC.busy ? 'Connecting\u2026' : 'Connect & Fetch Models',
        disabled: HC.busy, onclick: hcProbe }),
      h('button', { class: 'small ghost',
        text: HC.refreshing ? t('settings.hosted.refreshing', null, 'Refreshing\u2026') : t('settings.hosted.refresh_catalog', null, 'Refresh catalog'),
        title: t('settings.hosted.refresh_catalog_title', null, 'Refresh cached context-window and pricing metadata from models.dev'),
        disabled: HC.refreshing,
        onclick: hcRefreshCatalog }),
      h('span', { class: 'muted small-text grow',
        text: HC.probed ? 'live model list from ' + HC.base.trim()
                        : 'one GET to <base URL>/models (8s timeout) \u2014 nothing is written yet' })));
    if (HC.err) box.appendChild(h('div', { class: 'note-box err',
      text: HC.err + (HC.probed ? ' \u2014 the key could not be verified; the curated list below stays importable.' : '') }));
    if (HC.verified) box.appendChild(h('div', { class: 'hp-badge ok',
      text: '\u2713 Connected \u2014 ' + HC.models.length + ' model(s) available' }));
    if (HC.busy) { box.appendChild(h('div', { class: 'tip', text: 'Asking the provider what it has\u2026' })); return box; }
    if (!HC.probed) return box;
    // Step B: tick models, edit slugs, import as model-named profiles.
    if (!HC.models.length) {
      box.appendChild(h('div', { class: 'tip', text: 'That server reported no chat models.' }));
      return box;
    }
    var search = h('input', { type: 'text', class: 'grow hp-search', value: HC.search,
      placeholder: 'filter models\u2026', spellcheck: false, autocomplete: 'off' });
    search.addEventListener('input', function () { HC.search = search.value; hcRenderRows(); });
    box.appendChild(h('div', { class: 'hp-tools' }, search,
      h('button', { class: 'small ghost', text: 'Select All', onclick: function () { hcSetPicks(true); } }),
      h('button', { class: 'small ghost', text: 'Unselect All', onclick: function () { hcSetPicks(false); } }),
      h('span', { class: 'muted small-text', text: 'embedding / speech / moderation models are filtered out' })));
    HC.rows = h('div', {});
    box.appendChild(HC.rows);
    hcRenderRows();
    return box;
  }
  function openHostedDialog() {
    loadPresets();                            // at most one HTTP attempt; the
    hcSeed();                                 // fallback catalog is live
    HC.key = '';                              // SEC-01: a reopened dialog starts
                                              // with no lingering provider key
    HC.body = h('div', { class: 'hp-wrap' });
    HC.modal = PDC.modal(t('settings.hosted.title', null, 'Add Hosted Provider'), HC.body, [{ label: 'Close' }], { wide: true });
    hcRender();
    var f = HC.modal.box && HC.modal.box.querySelector('.hp-search');
    if (f) f.focus();
  }

  function rowKey(r) { return normUrl(r.server_url) + '::' + r.model_id; }
  function pickedRows() { return SCAN.rows.filter(function (r) { return SCAN.pick[rowKey(r)]; }); }
  function groupRows(skey) { return SCAN.rows.filter(function (r) { return normUrl(r.server_url) === skey; }); }
  function setPicks(rows, on) {
    rows.forEach(function (r) {
      if (!r.already_imported) SCAN.pick[rowKey(r)] = on;
    });
    if (SCAN.def && !SCAN.pick[SCAN.def]) SCAN.def = '';
    if (on && !SCAN.def) { var first = pickedRows()[0]; if (first) SCAN.def = rowKey(first); }
    render();
  }
  function fmtSize(bytes) {
    if (!bytes) return '';
    var gb = bytes / 1073741824;
    return gb >= 1 ? gb.toFixed(1) + ' GB' : Math.round(bytes / 1048576) + ' MB';
  }
  // Compact context windows for the hosted-provider picker: 200k, 1M, or an
  // honest dash when the provider/catalog reported nothing.
  function fmtCtx(n) {
    n = parseInt(n, 10) || 0;
    if (n <= 0) return '\u2014';
    if (n >= 1000000) {
      var m = n / 1000000;
      return (m % 1 ? m.toFixed(1) : String(m)) + 'M';
    }
    if (n >= 1000) return Math.round(n / 1000) + 'k';
    return String(n);
  }
  // Estimated USD per million tokens. Three decimals keep cheap providers
  // readable ($0.075, $0.150) without turning the column into noise.
  function fmtPrice(v) {
    v = Number(v);
    if (!isFinite(v) || v <= 0) return '\u2014';
    if (v < 0.01) return '$' + v.toFixed(4);
    if (v < 1) return '$' + v.toFixed(3);
    return '$' + v.toFixed(2);
  }
  function fmtPricePair(m) {
    var pin = Number(m.price_input_per_mtok || 0);
    var pout = Number(m.price_output_per_mtok || 0);
    if (pin <= 0 && pout <= 0) return '\u2014';
    return fmtPrice(pin) + ' / ' + fmtPrice(pout);
  }
  function discoveryTab() {
    var f = file(), names = Object.keys(f.profiles || {}).sort();
    var box = h('div', {});
    // Local-first: the tab leads with scanning this machine. Hosted providers
    // are reachable through the dialog button below — never as a card that
    // competes with the local scanner for attention.
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin:0 0 6px',
      text: 'Local servers \u2014 scan the models running on this machine and import them:' }));
    box.appendChild(scanner());
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin:14px 0 6px', text: 'Profiles in ' + (X.which === 'user' ? 'the user config' : 'this project') + ' \u2014 calibrate the ones you actually use:' }));
    if (!names.length) {
      box.appendChild(h('div', { class: 'tip', text: 'No profiles yet. Scan a local server above, add a hosted provider below, or create one manually \u2014 then import the models you want to use.' }));
    } else {
    var defName = (f.settings || {}).default_profile || '';
    names.forEach(function (n) {
      var p = f.profiles[n] || {};
      var sub = (p.model || '(no model set)') + (p.base_url ? ' @ ' + p.base_url : '');
      var cal = ((X.data && X.data.calibration) || {})[n] || {};
      var hosted = !!cal.is_hosted;
      var isImg = !!cal.is_image_model;
      var calibrating = profileCalibrating(n);
      // Two-part card: the identity block (name + pills over the model line)
      // shrinks and ellipsises; the action buttons never wrap mid-label.
      var row = h('div', { class: 'prow' },
        h('div', { class: 'prow-main' },
          h('div', { class: 'prow-head' },
            h('b', { class: 'prow-name ellip', text: n, title: 'open this profile', style: 'cursor:pointer', onclick: function () { gotoProfile(n); } }),
            n === X.data.active_profile ? h('span', { class: 'tag act', text: 'active' }) : null,
            n === defName ? h('span', { class: 'tag', text: 'default' }) : null,
            isImg ? h('span', { class: 'tag image', text: '\uD83C\uDFA8 image' }) : null,
            hosted ? h('span', { class: 'tag hosted', text: '\u2601 hosted' }) : null),
          h('div', { class: 'prow-sub mono ellip', text: sub, title: sub }),
          h('div', { class: 'prow-chips' }, calChips(cal)),
          h('div', { class: 'prow-cal small-text ' + (hosted ? 'muted' : cal.calibrated ? (cal.calibrated_stale ? 'stale' : 'ok') : 'muted'),
            text: calLine(cal), title: calTitle(cal) })),
        h('span', { class: 'prow-actions' },
          h('button', { class: 'small', text: calibrating
              ? t('settings.profile.calibrating', null, 'Calibrating\u2026')
              : (isImg ? t('settings.profile.probe_image', null, 'Probe image') : t('settings.profile.calibrate', null, 'Calibrate')),
            disabled: hosted || calibrating,
            title: hosted ? t('gui.menu.calibrate_hosted_disabled', null, 'Calibration disabled for hosted models')
                          : (isImg ? t('settings.profile.probe_image_title', null, 'Run a fast 1-call image check to verify endpoint readiness and latency')
                                    : t('settings.profile.calibrate_title', null, 'Measure this model and store the scores in its model card')),
            onclick: function () { calibrate(n, 'quick'); } }),
          calibrating ? h('span', { class: 'muted small-text',
            text: t('settings.profile.calibrating', null, 'Calibrating\u2026') }) : null,
          n === defName ? h('button', { class: 'small ghost', disabled: true, text: t('settings.profile.default', null, 'Default') })
            : h('button', { class: 'small', text: t('settings.profile.set_default', null, 'Set default'), onclick: function () { setDefaultProfile(n); } }),
          h('button', { class: 'small', text: t('gui.rename', null, 'Rename'), title: t('settings.profile.rename_title', null, 'Rename this profile (the default-profile and role references follow it)'), onclick: function () { renameProfileNamed(n); } }),
          h('button', { class: 'small danger', text: t('gui.delete', null, 'Delete'), onclick: function () { delProfileNamed(n); } })));
      box.appendChild(row);
    });
    }
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' },
      h('button', { class: 'small', text: t('settings.profile.new', null, '+ New profile'), onclick: newProfile }),
      h('button', { class: 'small', text: t('settings.profile.add_hosted', null, '+ Add Hosted Provider\u2026'), onclick: openHostedDialog,
        title: t('settings.profile.add_hosted_title', null, 'Connect a hosted API key, verify it live, and import its models as profiles') }),
      h('button', { class: 'small', text: t('gui.menu.calibrate_all', null, 'Calibrate Multiple\u2026'), onclick: calibrateAll,
        title: t('settings.profile.calibrate_all_title', null, 'Choose local profiles to calibrate (hosted models are skipped)') }),
      h('span', { class: 'muted small-text grow', text: t('settings.profile.calibrate_hint', null, 'Calibrating takes about a minute and streams to the Output tab.') })));
    return box;
  }
  function profileCalibrating(name) {
    var job = PDC.S && PDC.S.status && PDC.S.status.job;
    if (!job || job.kind !== 'calibrate') return false;
    var title = String(job.title || '');
    return title === 'calibrating profile ' + name ||
      title.indexOf('calibrating ' + name + ' (') === 0 ||
      title.indexOf('probing image ' + name + ' (') === 0;
  }
  // The calibration line under each profile row: when it was measured, the
  // score and the specialties the card tagged -- or the honest empty state.
  function calLine(cal) {
    if (cal.is_image_model) {
      if (cal.calibrated && (cal.image_ok || cal.card_score > 0)) {
        var lat = cal.image_latency_s ? ' (' + Number(cal.image_latency_s).toFixed(1) + 's)' : '';
        return t('gui.cal.image_verified', { latency: lat }, '\uD83C\uDFA8 Image \u00B7 \u2713 Verified' + lat);
      }
      return t('gui.cal.image_badge', null, '\uD83C\uDFA8 Image');
    }
    if (cal.is_hosted) return '\u2601 Hosted API \u2014 uses provider-table defaults automatically';
    if (!cal.calibrated) return 'Not calibrated yet';
    var line = 'Calibrated on ' + cal.calibrated_at + ' (score: ' + Number(cal.card_score || 0).toFixed(2);
    var tags = cal.specialties || [];
    if (tags.length) line += ', specialties: ' + tags.join(', ');
    line += ')';
    if (cal.calibrated_stale) line += ' \u2014 stale, re-calibrate';
    return line;
  }
  function calTitle(cal) {
    if (cal.is_image_model) {
      return cal.calibrated
        ? t('gui.cal.image_verified_tip', { at: cal.calibrated_at || '' },
            'Image generation model \u2014 verified ' + (cal.calibrated_at || '') + '.')
        : t('gui.cal.image_tip', null,
            'Image generation model \u2014 run Probe image to verify endpoint readiness.');
    }
    if (cal.is_hosted) return 'Calibration disabled for hosted models';
    if (!cal.calibrated) return 'Run Calibrate to measure this model and tune its defaults';
    var bits = ['score ' + Number(cal.card_score || 0).toFixed(2),
                'measured ' + cal.calibrated_at + ' (' + cal.calibrated_age_days + 'd ago)'];
    var ch = cal.card_choices || {};
    Object.keys(ch).forEach(function (k) {
      var v = ch[k];
      if (v === null || v === undefined || typeof v === 'object') return;
      bits.push(k + ': ' + v);
    });
    return bits.join('\n');
  }
  // Compact profile-card chips (WP-4203A): Fresh/Stale/Uncalibrated plus the
  // card's measured generation speed and edit-format cleanliness.
  function calChips(cal) {
    var chips = [];
    if (cal.is_hosted) {
      chips.push(h('span', { class: 'chip muted', text: 'Hosted' }));
      return chips;
    }
    if (cal.is_image_model) {
      chips.push(h('span', { class: 'chip', text: '\uD83C\uDFA8 Image' }));
      return chips;
    }
    if (!cal.calibrated) {
      chips.push(h('span', { class: 'chip muted', text: 'Uncalibrated' }));
      return chips;
    }
    chips.push(h('span', { class: 'chip ' + (cal.calibrated_stale ? 'warn' : 'ok'),
      text: cal.calibrated_stale ? 'Stale' : 'Fresh' }));
    if (cal.tok_per_s) {
      chips.push(h('span', { class: 'chip', text: Number(cal.tok_per_s).toFixed(1) + ' tok/s' }));
    }
    if (cal.edit_format) {
      chips.push(h('span', { class: 'chip', text: Math.round(Number(cal.edit_format) * 100) + '% edit-clean' }));
    }
    return chips;
  }
  function scanner() {
    var box = h('div', {});
    var url = h('input', { type: 'text', class: 'grow mono', placeholder: 'another server URL (optional)', value: SCAN.custom });
    url.addEventListener('input', function () { SCAN.custom = url.value; });
    var vram = h('input', { type: 'number', min: '1', step: '1', placeholder: 'e.g. 12', value: SCAN.vram });
    vram.addEventListener('input', function () { SCAN.vram = vram.value; });
    box.appendChild(h('div', { class: 'note-box' },
      'Find the models your local servers have loaded, then import only the ones you want. A scan reads nothing: nothing is written to the config until you press Import.',
      h('div', { class: 'row scan-controls', style: 'margin-top:8px' },
        h('button', { class: 'primary', text: SCAN.busy ? t('settings.scan.scanning', null, 'Scanning\u2026') : (SCAN.rows.length ? t('settings.scan.again', null, 'Scan again') : t('settings.scan.local', null, 'Scan local servers')), disabled: SCAN.busy, onclick: doScan }),
        url,
        h('label', { class: 'scan-vram' }, 'VRAM (GB)', vram)),
      // the hint gets its own line: inline in the row it competed with the
      // controls for width and clipped to half a sentence
      h('div', { class: 'muted small-text scan-hint', text: t('settings.scan.hint', null, 'probes LM Studio, Ollama, Lemonade, Strata, llama.cpp and your existing profiles') })));
    if (SCAN.err) box.appendChild(h('div', { class: 'note-box err', text: SCAN.err }));
    if (SCAN.busy) { box.appendChild(h('div', { class: 'tip', text: 'Asking each server what it has\u2026' })); return box; }
    if (!SCAN.rows.length) return box;
    var n = pickedRows().length;
    box.appendChild(h('div', { class: 'row scan-header' },
      h('span', { class: 'scan-header-title grow', text: t('settings.scan.header', { total: SCAN.rows.length, selected: n }, 'Scanned models (' + SCAN.rows.length + ') \u00b7 ' + n + ' selected') }),
      h('button', {
        id: 'scanCollapseBtn',
        type: 'button',
        class: 'small ghost',
        'aria-expanded': SCAN.collapsed ? 'false' : 'true',
        text: SCAN.collapsed
          ? '\u25B8 ' + t('settings.scan.show_list', null, 'Show list')
          : '\u25BE ' + t('settings.scan.hide_list', null, 'Hide list'),
        onclick: function () { SCAN.collapsed = !SCAN.collapsed; render(); }
      }),
      h('button', {
        id: 'scanCloseBtn',
        type: 'button',
        class: 'small ghost',
        title: t('settings.scan.close_title', null, 'Dismiss scanned models list'),
        text: '\u2715 ' + t('settings.scan.close', null, 'Close'),
        onclick: function () {
          SCAN.rows = [];
          SCAN.pick = {};
          SCAN.name = {};
          SCAN.def = '';
          SCAN.err = '';
          SCAN.collapsed = false;
          SCAN.collapsedGroups = {};
          SCAN.apiKey = {};
          render();
        }
      })));
    if (SCAN.collapsed) return box;
    // pick whole sets at once: with 15+ GGUFs on one server you tick the two
    // you want by unselecting everything, not by hunting fourteen checkboxes
    box.appendChild(h('div', { class: 'row', style: 'margin:10px 0 4px' },
      h('button', { class: 'small ghost', text: 'Select all', onclick: function () { setPicks(SCAN.rows, true); } }),
      h('button', { class: 'small ghost', text: 'Unselect all', onclick: function () { setPicks(SCAN.rows, false); } }),
      h('span', { class: 'muted small-text grow', text: 'tick only the models to import; the name box fixes version dots (\u201c3.8\u201d \u2192 \u201c3_8\u201d) as you type' })));
    var head = h('tr', {}, h('th', { text: 'import' }), h('th', { text: 'default' }), h('th', { text: 'profile name' }),
      h('th', { text: 'model' }), h('th', { text: 'ctx' }), h('th', { text: 'size' }), h('th', { text: '' }));
    var tbody = h('tbody', {});
    var last = '';
    SCAN.rows.forEach(function (r, i) {
      var k = rowKey(r);
      var skey = normUrl(r.server_url);
      var grpCollapsed = !!SCAN.collapsedGroups[skey];
      if (skey !== last) {
        last = skey;
        var grp = groupRows(skey);
        // A key-protected Strata/Avalon still lists its models (via /health),
        // but the import needs the key. The field lives on the server header
        // so one key covers every row in that group.
        var needsKey = grp.some(function (x) { return !!x.requires_api_key; });
        var keyInp = null;
        if (needsKey) {
          keyInp = h('input', { type: 'password', class: 'scan-key mono',
            value: SCAN.apiKey[skey] || '',
            placeholder: t('settings.scan.api_key_placeholder', null, 'API key (or STRATA_API_KEY)'),
            autocomplete: 'off', spellcheck: false });
          keyInp.addEventListener('input', function () { SCAN.apiKey[skey] = keyInp.value; });
        }
        tbody.appendChild(h('tr', { class: 'scan-server' }, h('td', { colspan: '7' },
          h('div', { class: 'sg-wrap' },
            h('div', { class: 'row sg-group' },
              h('button', {
                type: 'button',
                class: 'small ghost scan-fold',
                'aria-expanded': grpCollapsed ? 'false' : 'true',
                title: t('settings.scan.toggle_group', null, "Expand or collapse this server's models"),
                text: grpCollapsed ? '\u25B8' : '\u25BE',
                onclick: function () {
                  SCAN.collapsedGroups[skey] = !SCAN.collapsedGroups[skey];
                  render();
                }
              }),
              h('span', { class: 'grow mono small-text ellip', text: (r.provider || 'server') + '  \u00b7  ' + r.server_url + (grpCollapsed ? '  (' + grp.length + ')' : '') }),
              h('button', { class: 'small ghost', text: 'select all', onclick: function () { setPicks(grp, true); } }),
              h('button', { class: 'small ghost', text: 'unselect', onclick: function () { setPicks(grp, false); } })),
            needsKey ? h('div', { class: 'row sg-auth' },
              h('span', { class: 'tag warn', text: t('settings.scan.api_key_required', null, 'API key required') }),
              keyInp,
              h('span', { class: 'muted small-text', text: t('settings.scan.api_key_hint', null, 'The STRATA_API_KEY environment variable also works.') })) : null))));
      }
      if (grpCollapsed) return;
      var name = h('input', { type: 'text', class: 'mono', value: SCAN.name[k] === undefined ? r.suggested_profile_name : SCAN.name[k], disabled: r.already_imported });
      name.addEventListener('input', function () {
        var fixed = sanitizeName(name.value);
        if (fixed !== name.value) name.value = fixed;   // "qwen3.8" becomes "qwen3_8" live, so the import never trips on it
        SCAN.name[k] = name.value;
      });
      var cb = h('input', { type: 'checkbox', checked: !!SCAN.pick[k], disabled: !!r.already_imported,
        onchange: function (e) { SCAN.pick[k] = e.target.checked; if (!e.target.checked && SCAN.def === k) SCAN.def = ''; render(); } });
      var rd = h('input', { type: 'radio', name: 'importdefault', checked: SCAN.def === k, disabled: !!r.already_imported,
        onchange: function () { SCAN.def = k; if (!SCAN.pick[k]) { SCAN.pick[k] = true; } render(); } });
      tbody.appendChild(h('tr', { class: r.already_imported ? 'imp' : '' },
        h('td', {}, cb), h('td', {}, rd), h('td', {}, name),
        h('td', { class: 'mono small-text', text: r.model_id, title: r.model_id }),
        h('td', { class: 'small-text', text: r.context_length ? PDC.fmtInt(r.context_length) : '\u2014' }),
        h('td', { class: 'small-text muted', text: fmtSize(r.size_bytes) + (r.quant ? ' ' + r.quant : '') }),
        h('td', {},
          r.is_image_model ? h('span', { class: 'tag image', text: '\uD83C\uDFA8 image' }) : null,
          r.already_imported ? h('span', { class: 'tag', text: 'already imported' })
          : r.loaded ? h('span', { class: 'tag act', text: 'loaded' }) : null)));
    });
    box.appendChild(h('table', { class: 'scan-table' }, h('thead', {}, head), tbody));
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' },
      h('button', { class: 'primary', text: SCAN.importing ? 'Importing\u2026' : 'Import Selected (' + n + ')', disabled: !n || SCAN.importing, onclick: doImport }),
      h('span', { class: 'muted small-text grow', text: 'each import becomes an editable profile, so you can tune per-model limits afterwards' })));
    return box;
  }
  function doScan() {
    SCAN.busy = true; SCAN.err = ''; SCAN.rows = []; SCAN.collapsed = false; SCAN.collapsedGroups = {}; SCAN.apiKey = {}; render();
    var body = {};
    var extra = (SCAN.custom || '').trim();
    if (extra) body.urls = [extra];
    if (SCAN.vram) body.vram_gb = parseFloat(SCAN.vram) || 0;
    PDC.api('/api/models/scan', body).then(function (j) {
      SCAN.busy = false;
      if (!j.ok) { SCAN.err = 'Scan failed: ' + (j.detail || 'bad response'); render(); return; }
      var seenRow = {};
      SCAN.rows = (j.models || []).filter(function (r) {   // one row per server+model, whatever URL spelling it arrived under
        var rk = rowKey(r);
        if (seenRow[rk]) return false;
        seenRow[rk] = 1; return true;
      });
      SCAN.pick = {}; SCAN.name = {}; SCAN.def = '';
      SCAN.rows.forEach(function (r) {
        var k = rowKey(r);
        SCAN.pick[k] = !r.already_imported;
        SCAN.name[k] = r.suggested_profile_name;
      });
      if (!SCAN.rows.length) SCAN.err = 'No server answered. Start LM Studio / Ollama / llama.cpp, or type its URL above (it must end in /v1 for OpenAI-style servers).';
      else {
        var first = SCAN.rows.filter(function (r) { return SCAN.pick[rowKey(r)]; })[0];
        if (first) SCAN.def = rowKey(first);
      }
      render();
    });
  }
  function _isLoopbackUrl(u) {
    var m = String(u || '').match(/^[a-z][a-z0-9+.-]*:\/\/([^/:?#]+)/i);
    if (!m) return false;
    var host = m[1].toLowerCase();
    return host === 'localhost' || host === '127.0.0.1' || host === '0.0.0.0' || host === '::1' || host === '[::1]';
  }
  function _localGpuVramGb() {
    var mem = PDC.getMemory && PDC.getMemory();
    var v = mem && mem.vram;
    if (!v) return 0;
    var cards = v.cards || [];
    var gb = 0;
    cards.forEach(function (c) { var t = Number(c.total_gb || 0); if (t > gb) gb = t; });
    if (!gb) gb = Number(v.total_gb || 0);
    return gb >= 1 ? Math.round(gb) : 0;
  }
  function doImport() {
    var sel = pickedRows();
    if (!sel.length) return;
    var typedVram = parseFloat(SCAN.vram) || 0;
    var localVram = typedVram ? 0 : _localGpuVramGb();
    var list = sel.map(function (r) {
      var k = rowKey(r);
      var pname = sanitizeName(SCAN.name[k] || r.suggested_profile_name);
      SCAN.name[k] = pname;
      // Only attach this machine's detected GPU VRAM to loopback servers;
      // a LAN server (e.g. a 24 GB homelab box from an 8 GB laptop) keeps
      // vram_gb unset unless the user explicitly entered the server's VRAM.
      var rowVram = typedVram || (_isLoopbackUrl(r.server_url) ? localVram : 0);
      var item = { profile_name: pname, provider: r.provider || '',
        base_url: r.server_url, model: r.model_id,
        context_length: r.context_length || 0, vram_gb: rowVram,
        is_image_model: !!r.is_image_model,
        set_default: SCAN.def === k };
      var key = (SCAN.apiKey[normUrl(r.server_url)] || '').trim();
      if (key) item.api_key = key;
      return item;
    });
    var bad = list.filter(function (m) { return !/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(m.profile_name); });
    if (bad.length) { PDC.toast('Profile names may use letters, digits, - and _: ' + bad.map(function (m) { return '"' + m.profile_name + '"'; }).join(', '), true); return; }
    SCAN.importing = true; render();
    PDC.api('/api/models/import', { models: list }).then(function (j) {
      SCAN.importing = false;
      if (!j.ok) { SCAN.err = 'Import failed: ' + (j.detail || 'bad response'); render(); return; }
      var done = {};
      (j.imported || []).concat(j.skipped || []).forEach(function (nm) { done[nm] = 1; });
      SCAN.rows.forEach(function (r) {
        var k = rowKey(r);
        if (done[SCAN.name[k] || r.suggested_profile_name]) { r.already_imported = true; SCAN.pick[k] = false; if (SCAN.def === k) SCAN.def = ''; }
      });
      SCAN.collapsed = true;
      X.data = j; pickDefaults(); render();
      PDC.toast((j.imported || []).length + ' profile(s) imported' + ((j.skipped || []).length ? ', ' + j.skipped.length + ' already there' : '') + (j.default_profile ? '; default is "' + j.default_profile + '"' : ''));
      PDC.refreshState();
    });
  }
  function calibrate(name, mode) {
    var cal = ((X.data && X.data.calibration) || {})[name] || {};
    if (cal.is_hosted) {
      var p = ((file().profiles || {})[name]) || {};
      PDC.toast('Calibration is only for local models. Profile \'' + name + '\' (' + (p.model || '') + ') is a hosted provider model and uses provider-table defaults automatically.', true);
      return;
    }
    if (cal.is_image_model) {
      var imgMsg = t('gui.cal.probe_image_confirm', { name: name },
        'Probe image profile \u201c' + name + '\u201d?\n\nRuns one fast 512\u00d7512 image check to verify the server and measure latency.');
      PDC.confirm(imgMsg, t('gui.cal.probe_image', null, 'Probe image')).then(function (ok) {
        if (!ok) return;
        PDC.api('/api/models/calibrate', { profile: name, mode: 'quick' }).then(function (j) {
          if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
          PDC.toast('Probing image profile "' + name + '" \u2014 watch the Output tab.');
          PDC.refreshState();
        });
      });
      return;
    }
    var picked = (mode === 'full') ? 'full' : 'quick';
    var rQuick = h('input', { type: 'radio', name: 'calMode', value: 'quick', checked: picked === 'quick',
      onchange: function () { if (rQuick.checked) picked = 'quick'; } });
    var rFull = h('input', { type: 'radio', name: 'calMode', value: 'full', checked: picked === 'full',
      onchange: function () { if (rFull.checked) picked = 'full'; } });
    var body = h('div', {},
      h('p', { style: 'margin:0 0 10px', text: t('gui.cal.choose_mode', { name: name },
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
    PDC.modal(t('gui.cal.title', { name: name }, 'Calibrate \u201c' + name + '\u201d'), body, [
      { label: t('gui.cal.cancel', null, 'Cancel') },
      { label: t('gui.cal.run', null, 'Run calibration'), primary: true, onclick: function () {
        PDC.api('/api/models/calibrate', { profile: name, mode: picked }).then(function (j) {
          if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
          PDC.toast('Calibrating "' + name + '" (' + picked + ') \u2014 watch the Output tab.');
          PDC.refreshState();
        });
      } }
    ], { narrow: true });
  }
  // Choose and calibrate one or more local profiles. Hosted profiles are
  // excluded; the default selection prioritizes missing or stale cards.
  function calibrateAll() {
    PDC.api('/api/settings').then(function (d) {
      var cal = d.calibration || {};
      var names = {};
      ['user', 'project'].forEach(function (w) {
        Object.keys((d[w] || {}).profiles || {}).forEach(function (n) { names[n] = 1; });
      });
      var all = Object.keys(names).sort();
      var local = all.filter(function (n) { return !(cal[n] || {}).is_hosted; });
      var hostedCount = all.length - local.length;
      if (!local.length) {
        PDC.toast('No local model profiles to calibrate' + (hostedCount ? ' \u2014 ' + hostedCount + ' hosted profile(s) use provider-table defaults automatically.' : '.'), true);
        return;
      }
      var before = {};
      local.forEach(function (n) { before[n] = (cal[n] || {}).calibrated_at || ''; });
      var rows = {};
      var list = h('div', { class: 'calall-list' });
      var checkboxes = {};
      local.forEach(function (n) {
        var meta = cal[n] || {};
        var body = ((d.project || {}).profiles || {})[n] || ((d.user || {}).profiles || {})[n] || {};
        var checkbox = h('input', { type: 'checkbox',
          checked: !meta.calibrated || !!meta.calibrated_stale,
          'aria-label': n });
        checkboxes[n] = checkbox;
        var state = h('span', { class: 'calall-state muted',
          text: meta.calibrated
            ? (meta.calibrated_stale
              ? t('settings.calall.stale', null, 'stale card')
              : t('settings.calall.fresh', null, 'fresh card'))
            : t('settings.calall.not_calibrated', null, 'not calibrated') });
        var row = h('label', { class: 'calall-row' },
          checkbox,
          h('b', { class: 'calall-name', text: n }),
          h('span', { class: 'muted small-text mono ellip', text: body.model || '', title: body.model || '' }),
          state);
        rows[n] = { state: state, row: row, checkbox: checkbox };
        list.appendChild(row);
      });
      function selectedNow() {
        return local.filter(function (n) { return checkboxes[n].checked; });
      }
      var reChk = h('input', { type: 'checkbox' });
      var modeSel = h('select', { 'aria-label': t('gui.cal.mode_label', null, 'Calibration mode') }, [
        h('option', { value: 'quick', text: t('gui.cal.mode_quick', null, 'Quick (recommended)') }),
        h('option', { value: 'full', text: t('gui.cal.mode_full', null, 'Full suite') })
      ]);
      modeSel.value = 'quick';
      var progress = h('div', { class: 'calall-progress muted small-text' });
      var selectAll = h('button', { class: 'small', text: t('settings.calall.select_all', null, 'Select all'),
        onclick: function () { local.forEach(function (n) { checkboxes[n].checked = true; }); updateCount(); } });
      var selectNeeded = h('button', { class: 'small', text: t('settings.calall.select_needed', null, 'Uncalibrated / stale'),
        onclick: function () { local.forEach(function (n) {
          var meta = cal[n] || {};
          checkboxes[n].checked = !meta.calibrated || !!meta.calibrated_stale;
        }); updateCount(); } });
      var clearSelection = h('button', { class: 'small', text: t('settings.calall.clear', null, 'Clear'),
        onclick: function () { local.forEach(function (n) { checkboxes[n].checked = false; }); updateCount(); } });
      var body = h('div', {},
        h('p', { style: 'margin:0 0 8px', text: t('settings.calall.description', null,
          'Choose local profiles to calibrate. Models load one at a time; progress streams to the Output tab.') }),
        h('div', { class: 'row', style: 'margin:0 0 6px;gap:6px;flex-wrap:wrap' },
          selectAll, selectNeeded, clearSelection),
        list,
        h('div', { class: 'row', style: 'margin-top:8px;gap:12px;flex-wrap:wrap' },
          h('label', { class: 'chk' }, reChk,
            t('settings.calall.recalibrate', null,
              'Re-calibrate models that already have a fresh card')),
          h('label', { class: 'row', style: 'gap:6px;align-items:center' },
            h('span', { class: 'small-text muted', text: t('gui.cal.mode_label', null, 'Mode') }),
            modeSel)),
        hostedCount ? h('div', { class: 'muted small-text', style: 'margin-top:6px',
          text: t('settings.calall.hosted_excluded', { n: hostedCount },
            hostedCount + ' hosted profile(s) excluded \u2014 hosted provider models use provider-table defaults automatically.') }) : null,
        progress);
      var modal = PDC.modal(t('settings.calall.title', null, 'Calibrate Multiple'), body, [
        { label: t('gui.cal.cancel', null, 'Cancel') },
        { label: t('settings.calall.stale_only', null, 'Re-calibrate Stale Only'), stay: true,
          onclick: function () { start(true); } },
        { label: t('settings.calall.run', { n: selectedNow().length },
            'Calibrate ' + selectedNow().length + ' selected profile(s)'), primary: true, stay: true,
          onclick: function () { start(false); } }
      ], { onClose: function () { if (timer) clearTimeout(timer); } });
      var foot = modal.box.querySelector('.modal-foot');
      var runButton = foot && foot.lastElementChild;
      var staleButton = foot && foot.children.length > 1 ? foot.children[1] : null;
      var timer = 0, started = false;
      local.forEach(function (n) {
        checkboxes[n].addEventListener('change', updateCount);
      });
      function updateCount() {
        if (!runButton) return;
        var count = selectedNow().length;
        var label = t('settings.calall.run', { n: count },
          'Calibrate ' + count + ' selected profile(s)');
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
        PDC.api('/api/state').then(function (st) {
          var cmap = st.calibration || {};
          var done = 0;
          var selected = selectedNow();
          selected.forEach(function (n) {
            var meta = cmap[n] || {};
            if (meta.calibrated && meta.calibrated_at && meta.calibrated_at !== before[n]) {
              setState(n, t('settings.calall.calibrated', null, '\u2713 calibrated'), 'ok'); done++;
            }
          });
          var j = st.job;
          if (j && j.kind === 'calibrate') {
            progress.textContent = (j.title || t('settings.profile.calibrating', null, 'Calibrating\u2026')) +
              ' \u2014 ' + done + '/' + selected.length + ' ' +
              t('settings.calall.saved', null, 'profile(s) calibrated');
            timer = setTimeout(poll, 2000);
            return;
          }
          // job ended: fresh cards that were skipped keep their old stamp
          selected.forEach(function (n) {
            var meta = cmap[n] || {};
            if (meta.calibrated && meta.calibrated_at && meta.calibrated_at !== before[n]) return;
            setState(n, before[n] && !meta.calibrated_stale
              ? t('settings.calall.skipped', null, 'skipped (fresh card)')
              : (meta.calibrated
                ? t('settings.calall.stale', null, 'stale card')
                : t('settings.calall.not_calibrated', null, 'not calibrated')), 'muted');
          });
          progress.textContent = t('settings.calall.finished', { done: done },
            'Finished \u2014 ' + done + ' profile(s) calibrated.');
          PDC.refreshState();
          if (foot) foot.innerHTML = '';
          setTimeout(function () { modal.close(); PDC.refreshState(); }, 1600);
        }, function () { timer = setTimeout(poll, 3000); });
      }
      function start(staleOnly) {
        if (started) return;
        var selected = selectedNow();
        if (!selected.length) { updateCount(); return; }
        started = true;
        selected.forEach(function (n) { checkboxes[n].disabled = true; });
        selectAll.disabled = selectNeeded.disabled = clearSelection.disabled = true;
        PDC.api('/api/calibrate/all', { profiles: selected,
          recalibrate: reChk.checked, stale_only: !!staleOnly,
          mode: modeSel.value || 'quick' }).then(function (j) {
          if (!j.ok) {
            PDC.toast(j.detail || 'could not start the calibration', true);
            started = false;
            selected.forEach(function (n) { checkboxes[n].disabled = false; });
            selectAll.disabled = selectNeeded.disabled = clearSelection.disabled = false;
            updateCount();
            return;
          }
          if (foot) foot.innerHTML = '';
          progress.textContent = t('settings.calall.starting', null, 'Starting\u2026');
          reChk.disabled = true;
          modeSel.disabled = true;
          poll();
        });
      }
    });
  }
  PDC.calibrateAll = calibrateAll;
  function setDefaultProfile(name) {
    save({ file: X.which, profile: null, changes: { default_profile: name } }, '/api/settings/set', '"' + name + '" is now the default profile.');
  }
  function delProfileNamed(name) {
    PDC.confirm('Delete profile \u201c' + name + '\u201d from ' + (X.which === 'user' ? 'the user config' : 'this project') + '?\n\nA .bak copy of the file is kept, so this can be undone.', 'Delete', true).then(function (ok) {
      if (ok) save({ file: X.which, action: 'delete', name: name }, '/api/settings/profile', 'Profile deleted.').then(function () { X.profile = ''; pickDefaults(); render(); });
    });
  }
  function renameProfileNamed(oldName) {
    askName('Rename profile \u201c' + oldName + '\u201d to', oldName, function (raw) {
      var name = sanitizeName(raw);
      if (!name || name === oldName) return;
      if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(name)) {
        PDC.toast('Profile names may use letters, digits, - and _: "' + name + '"', true);
        return;
      }
      // The backend retargets default_profile / roles and reloads STATE;
      // save() re-renders the modal and PDC.refreshState() updates the
      // header Profile dropdown in one shot.
      save({ file: X.which, old_name: oldName, new_name: name }, '/api/profiles/rename',
        'Renamed \u201c' + oldName + '\u201d to \u201c' + name + '\u201d.')
        .then(function (j) { if (j && j.ok) { if (X.profile === oldName) X.profile = name; render(); } });
    });
  }
  function gotoProfile(name) { X.profile = name; X.pending = {}; X.tab = 'profiles'; render(); }

  // ----- profiles ----------------------------------------------------------------------
  // Dual-GPU / Scout + Architect pairing. TECHNIQUES.md #28: a 24 GB card
  // holds the planner/editor while a small model on a second port does the
  // gather lookup loop. The write is one comment-preserving config patch
  // (POST /api/settings/scout), so it works on a one-GPU machine today too.
  function scoutSection(f) {
    var names = Object.keys(f.profiles || {}).sort();
    var current = (f.settings || {});
    if (!PAIR.architect || names.indexOf(PAIR.architect) < 0) {
      PAIR.architect = (X.data.active_profile && names.indexOf(X.data.active_profile) >= 0)
        ? X.data.active_profile
        : (current.default_profile && names.indexOf(current.default_profile) >= 0
           ? current.default_profile : (names[0] || ''));
    }
    if (!PAIR.scout) {
      PAIR.scout = (current.scout_profile && names.indexOf(current.scout_profile) >= 0)
        ? current.scout_profile : '__new__';
      PAIR.starter = PAIR.scout === '__new__';
    } else if (PAIR.scout !== '__new__' && names.indexOf(PAIR.scout) < 0) {
      // the selected file changed under us (user <-> project)
      PAIR.scout = (current.scout_profile && names.indexOf(current.scout_profile) >= 0)
        ? current.scout_profile : '__new__';
    }
    var currentScout = String(current.scout_profile || '').trim();
    var currentArch = String(current.default_profile || PAIR.architect || '').trim();
    var statusText = currentScout
      ? t('settings.pair.paired', { arch: currentArch || '?', scout: currentScout },
          'Paired: ' + (currentArch || '?') + ' + ' + currentScout)
      : t('settings.pair.not_configured', null, 'Not configured');
    var head = h('button', {
      type: 'button',
      class: 'pair-head',
      'aria-expanded': PAIR.open ? 'true' : 'false',
      title: t('settings.pair.toggle_title', null, 'Show or hide the Scout + Architect pairing form'),
      onclick: function () { PAIR.open = !PAIR.open; render(); }
    },
      h('span', { class: 'pair-caret', text: PAIR.open ? '\u25BE' : '\u25B8' }),
      h('b', { text: t('settings.pair.title', null, 'Dual-GPU / Scout + Architect Pairing') }),
      !PAIR.open ? h('span', { class: 'tag pair-status' + (currentScout ? ' act' : ''), text: statusText }) : null,
      h('span', { class: 'grow' }),
      h('span', { class: 'muted small-text',
        text: PAIR.open ? t('settings.pair.hide', null, 'Hide') : t('settings.pair.configure', null, 'Configure') }));
    var box = h('div', { class: 'note-box pair-box' }, head);
    // Collapsed by default: the profile editor is what people come here for,
    // so the one-time pairing setup stays out of the way until asked for.
    if (!PAIR.open) return box;
    var archSel = h('select', {}, names.map(function (n) {
      return h('option', { value: n, text: n });
    }));
    archSel.value = PAIR.architect;
    archSel.addEventListener('change', function () { PAIR.architect = archSel.value; });
    var scoutOpts = names.map(function (n) { return [n, n]; });
    scoutOpts.push(['__new__', '\u2795 ' + t('settings.pair.create_starter', null, 'Create a starter Scout profile\u2026')]);
    var scoutSel = h('select', {}, scoutOpts.map(function (o) {
      return h('option', { value: o[0], text: o[1] });
    }));
    scoutSel.value = PAIR.scout;
    var starter = h('div', {});
    function paintStarter() {
      PDC.clear(starter);
      if (scoutSel.value !== '__new__') return;
      var nm = h('input', { type: 'text', value: PAIR.newName, placeholder: 'scout' });
      nm.addEventListener('input', function () { PAIR.newName = nm.value; });
      var base = h('input', { type: 'text', value: PAIR.base, class: 'grow', spellcheck: false });
      base.addEventListener('input', function () { PAIR.base = base.value; });
      var model = h('input', { type: 'text', value: PAIR.model, class: 'grow', spellcheck: false, placeholder: t('settings.pair.model_ph', null, 'model id on the second server') });
      model.addEventListener('input', function () { PAIR.model = model.value; });
      var vram = h('input', { type: 'number', value: PAIR.vram, min: 1, placeholder: 'GB' });
      vram.addEventListener('input', function () { PAIR.vram = vram.value; });
      var tier = h('select', {}, ['tiny', 'small', 'medium'].map(function (v) {
        return h('option', { value: v, text: v });
      }));
      tier.value = PAIR.tier;
      tier.addEventListener('change', function () { PAIR.tier = tier.value; });
      starter.appendChild(h('div', { class: 'form' },
        h('label', { text: t('settings.pair.starter_name', null, 'Scout profile name') }), nm,
        h('label', { text: t('settings.pair.base_url', null, 'Second server base URL') }), base,
        h('label', { text: t('settings.pair.model_id', null, 'Scout model id') }), model,
        h('label', { text: t('settings.pair.vram', null, 'VRAM (GB)') }), vram,
        h('label', { text: t('settings.pair.tier', null, 'Tier') }), tier));
      starter.appendChild(h('div', { class: 'muted small-text',
        text: t('settings.pair.starter_hint', null, 'Starter default: http://localhost:11434/v1 (Ollama) or :1235/v1 for a second llama.cpp. The endpoint is never probed here, so an offline second GPU can be configured now.') }));
    }
    scoutSel.addEventListener('change', function () { PAIR.scout = scoutSel.value; paintStarter(); });
    paintStarter();
    var msg = h('div', { class: 'muted small-text', text: PAIR.msg || '' });
    var saveLbl = PAIR.busy ? t('settings.pair.saving', null, 'Saving\u2026') : t('settings.pair.save', null, 'Save pairing');
    var saveBtn = h('button', { class: 'primary', text: PAIR.busy ? saveLbl : picardText(saveLbl),
      title: PAIR.busy ? null : (picardTitle(saveLbl) || null),
      disabled: PAIR.busy || !names.length || X.which !== 'user', onclick: function () {
        var scout = scoutSel.value === '__new__' ? PAIR.newName.trim() : scoutSel.value;
        if (!PAIR.architect || !scout) { PDC.toast(t('settings.pair.pick_error', null, 'Pick an architect and a scout.'), true); return; }
        var payload = { architect: PAIR.architect, scout: scout };
        if (scoutSel.value === '__new__') {
          payload.create_scout = true;
          payload.scout_base_url = PAIR.base;
          payload.scout_model = PAIR.model;
          payload.scout_vram_gb = PAIR.vram;
          payload.scout_tier = PAIR.tier;
        }
        PAIR.busy = true; PAIR.msg = ''; render();
        PDC.api('/api/settings/scout', payload).then(function (j) {
          PAIR.busy = false;
          if (!j.ok) { PAIR.msg = j.detail || 'could not save the pairing'; render(); return; }
          X.data = j;
          PAIR.msg = 'Paired ' + j.scout.architect + ' (architect) + ' + j.scout.scout + ' (scout).';
          PAIR.scout = j.scout.scout;
          PDC.toast(t('settings.pair.saved', null, 'Scout + Architect pairing saved.'));
          PDC.refreshState();             // the topbar Scout badge follows
          render();
        }, function () {
          PAIR.busy = false; PAIR.msg = 'The GUI server did not answer.'; render();
        });
      } });
    box.appendChild(h('div', { class: 'pair-body' },
      h('div', { class: 'small-text',
        text: t('settings.pair.description', null, 'The architect is the active planner/editor profile (typically a 24B-35B model on the 24 GB card). The scout is a 4B-9B model on a second GPU/port that answers gather lookup steps, so its reads never evict the architect\u2019s prefix. Saving writes default_profile + scout_profile in one comment-preserving edit and updates the topbar Scout badge.') }),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('label', { text: t('settings.pair.architect', null, 'Architect') }), archSel,
        h('label', { text: t('settings.pair.scout', null, 'Scout') }), scoutSel, saveBtn),
      X.which !== 'user' ? h('div', { class: 'muted small-text', text: t('settings.pair.user_only', null, 'The pairing is saved in the user config; switch Editing to User config to change it.') }) : null,
      starter, msg));
    return box;
  }

  function profilesTab() {
    var f = file(), names = Object.keys(f.profiles || {}).sort();
    var defName = (f.settings || {}).default_profile || '';
    var calMap = (X.data && X.data.calibration) || {};
    var list = h('div', { class: 'plist' });
    names.forEach(function (n) {
      var cal = calMap[n] || {};
      var p = f.profiles[n] || {};
      var model = p.model ? ' (' + p.model + ')' : '';
      var scoreChip = null;
      if (cal.is_image_model) {
        scoreChip = h('span', { class: 'tag image', text: '\uD83C\uDFA8', title: calTitle(cal) });
      } else if (cal.is_hosted) {
        scoreChip = h('span', { class: 'tag hosted', text: '\u2601', title: calTitle(cal) });
      } else if (cal.calibrated) {
        var scoreText = '\u2713 ' + Number(cal.card_score || 0).toFixed(2);
        scoreChip = h('span', {
          class: 'tag ' + (cal.calibrated_stale ? 'warn' : 'act'),
          text: scoreText,
          title: calTitle(cal)
        });
      }
      list.appendChild(h('div', {
        class: 'pitem' + (n === X.profile ? ' on' : ''),
        title: n + model,
        onclick: function () { X.profile = n; X.pending = {}; render(); }
      },
        h('span', { class: 'pname grow', text: n, title: n + model }),
        scoreChip,
        n === X.data.active_profile ? h('span', { class: 'tag act', text: 'active' }) : null,
        n === defName ? h('span', { class: 'tag', text: 'default' }) : null));
    });
    if (!names.length) list.appendChild(h('div', { class: 'tip', text: 'No profiles in this file.' }));
    var side = h('div', {}, list, h('div', { class: 'row', style: 'margin-top:8px' },
      h('button', { class: 'small', text: '+ New', onclick: newProfile }),
      h('button', { class: 'small', text: 'Duplicate', disabled: !X.profile, onclick: dupProfile }),
      h('button', { class: 'small', text: t('gui.rename', null, 'Rename'), disabled: !X.profile, title: t('settings.profile.rename_title', null, 'Rename this profile (the default-profile and role references follow it)'), onclick: function () { renameProfileNamed(X.profile); } }),
      h('button', { class: 'small danger', text: t('gui.delete', null, 'Delete'), disabled: !X.profile, onclick: delProfile }),
      // The hosted-provider dialog lives right in this toolbar (it used to be
      // a card on top of both tabs): whoever manages profiles can connect a
      // hosted API and import its models without detouring anywhere.
      h('button', { class: 'small', text: t('settings.profile.add_hosted', null, '+ Add Hosted Provider\u2026'), onclick: openHostedDialog,
        title: t('settings.profile.add_hosted_title', null, 'Connect a hosted API key, verify it live, and import its models as profiles') })));
    return h('div', {},
      scoutSection(f),
      h('div', { class: 'set-layout' }, side,
        X.profile ? profileForm(f.profiles[X.profile] || {})
          : h('div', { class: 'tip', text: 'Create a profile to point pedacito at a model.' })));
  }
  function askName(title, initial, then) {
    var inp = h('input', { type: 'text', value: initial || '', class: 'grow', placeholder: 'e.g. qwen-27b' });
    PDC.modal(title, h('div', { class: 'row' }, inp), [{ label: 'Cancel' }, { label: 'OK', primary: true, onclick: function () { then(inp.value.trim()); } }], { narrow: true });
    setTimeout(function () { inp.focus(); }, 30);
  }
  function newProfile() {
    askName('New profile name', '', function (name) {
      if (!name) return;
      save({ file: X.which, action: 'create', name: name, values: { base_url: 'http://localhost:1234/v1', model: 'model-id' } }, '/api/settings/profile', 'Profile created \u2014 fill in its model.').then(function (j) { if (j.ok) { X.profile = name; render(); } });
    });
  }
  function dupProfile() {
    askName('Duplicate "' + X.profile + '" as', X.profile + '-copy', function (name) {
      if (!name) return;
      save({ file: X.which, action: 'duplicate', name: name, source: X.profile }, '/api/settings/profile', 'Profile duplicated.').then(function (j) { if (j.ok) { X.profile = name; render(); } });
    });
  }
  function delProfile() {
    PDC.confirm('Delete profile "' + X.profile + '" from this file? (A .bak copy of the file is kept.)', 'Delete', true).then(function (ok) {
      if (ok) save({ file: X.which, action: 'delete', name: X.profile }, '/api/settings/profile', 'Profile deleted.').then(function () { X.profile = ''; pickDefaults(); render(); });
    });
  }

  function pendingFor(key) { return X.pending[key]; }
  function setPending(key, v, row) {
    if (v === undefined) delete X.pending[key]; else X.pending[key] = v;
    if (row) row.classList.toggle('mod', key in X.pending);
    var b = document.getElementById('savePending');
    if (b) {
      var n = Object.keys(X.pending).length;
      b.disabled = !n;
      var sem = n ? ('Save ' + n + ' change' + (n === 1 ? '' : 's')) : t('settings.no_changes', null, 'No changes');
      b.textContent = n ? picardText(sem) : sem;
      b.title = n ? picardTitle(sem) : '';
    }
  }
  function commit(profile) {
    var changes = {}, removes = [];
    Object.keys(X.pending).forEach(function (k) { if (X.pending[k] === null) removes.push(k); else changes[k] = X.pending[k]; });
    return save({ file: X.which, profile: profile || null, changes: changes, removes: removes }, '/api/settings/set');
  }

  function profileControl(form, key, body) {
    var item = schemaItem(key); if (!item) return;
    var cur = key === 'api_key' ? undefined : body[key];
    var el = control(item, cur, function (v) {
      setPending(key, v);
      if (key === 'thinking_level') {
        var nextDisable;
        if (v === 'off' && body.disable_thinking === false) nextDisable = true;
        else if (v && v !== 'default' && v !== 'off' && body.disable_thinking === true) nextDisable = false;
        if (nextDisable !== undefined) {
          setPending('disable_thinking', nextDisable);
          var dtEl = form.querySelector('[data-setting-key="disable_thinking"]');
          if (dtEl) dtEl.value = String(nextDisable);
        }
      }
    }, placeholderFor(item), inheritLabel(item));
    if (el && el.setAttribute) el.setAttribute('data-setting-key', key);
    if (key === 'model') el.setAttribute('list', 'modelOptions');
    form.appendChild(h('label', { text: key, title: item.help }));
    form.appendChild(key === 'model' ? h('div', { class: 'row' }, h('div', { class: 'grow' }, el), h('datalist', { id: 'modelOptions' }, X.models.map(function (m) { return h('option', { value: m }); }))) : el);
    var helpText = item.help || '';
    if (key === 'thinking_level') {
      var tspec = profileThinkingSpec();
      if (tspec && tspec.ui_hint) {
        helpText = helpText ? (helpText + ' \u2014 ' + tspec.ui_hint) : tspec.ui_hint;
      }
    }
    if (helpText) form.appendChild(h('div', { class: 'help', text: helpText.length > 200 ? helpText.slice(0, 197) + '\u2026' : helpText }));
  }
  function profileForm(body) {
    var name = X.profile;
    // Reasoning & execution overrides go FIRST: on a small local model these
    // decide the quality of every answer, and they are exactly what a
    // calibration writes; the generic form lists the connection settings.
    var ovr = h('div', { class: 'form' });
    REASONING.forEach(function (key) { profileControl(ovr, key, body); });
    var form = h('div', { class: 'form' });
    COMMON.forEach(function (key) { profileControl(form, key, body); });
    var result = h('div', { class: 'muted small-text', style: 'margin-top:8px' });
    var extras = Object.keys(body).filter(function (k) {
      return COMMON.indexOf(k) < 0 && REASONING.indexOf(k) < 0 && k.charAt(0) !== '_'; });
    var adv = h('div', { style: 'margin-top:14px' });
    if (extras.length) {
      adv.appendChild(h('div', { class: 'muted small-text', text: 'Other overrides set in this profile:' }));
      extras.forEach(function (k) {
        var v = body[k];
        adv.appendChild(h('div', { class: 'row small-text' }, h('code', { text: k }), h('span', { class: 'muted grow mono', text: typeof v === 'object' ? JSON.stringify(v) : String(v) }),
          h('button', { class: 'ghost small', text: 'remove', onclick: function () { X.pending = {}; X.pending[k] = null; commit(name); } })));
      });
    }
    var mkDefault = h('button', { text: 'Make default', onclick: function () {
      save({ file: X.which, profile: null, changes: { default_profile: name } }, '/api/settings/set', '"' + name + '" is now the default profile.'); } });
    var cal = ((X.data && X.data.calibration) || {})[name] || {};
    var calCh = (cal.calibrated && !cal.is_hosted && !cal.is_image_model) ? (cal.card_choices || {}) : null;
    var calBanner = null;
    if (calCh && (calCh.temperature !== undefined || calCh.temperature_answer !== undefined)) {
      var parts = [];
      if (calCh.temperature !== undefined) parts.push('temperature ' + calCh.temperature);
      if (calCh.temperature_answer !== undefined) parts.push('temperature_answer ' + calCh.temperature_answer);
      if (calCh.context_tokens) parts.push('context ' + PDC.fmtInt(calCh.context_tokens));
      var famTag = calCh.arch_family ? ' (' + calCh.arch_family + ')' : '';
      calBanner = h('div', { class: 'muted small-text', style: 'margin:0 0 8px',
        text: 'Calibrated card active' + famTag + ': ' + parts.join(' \u00b7 ') + ' \u2014 leave blank below to use these calibrated values, or type a number to override.' });
    }
    return h('div', {},
      h('div', { class: 'ovr-group' },
        h('div', { class: 'ovr-head' },
          h('b', { text: 'Reasoning & Execution Overrides' }),
          h('span', { class: 'muted small-text', text: 'how this model thinks and lands edits \u2014 blank fields use the calibrated card (if present), else universal defaults' })),
        calBanner,
        ovr),
      h('div', { class: 'ovr-group' },
        h('div', { class: 'ovr-head' }, h('b', { text: 'Connection & Capabilities' })),
        form),
      adv, result,
      h('div', { class: 'row', style: 'margin-top:12px' },
        h('button', { id: 'savePending', class: 'primary', text: 'No changes', disabled: true, onclick: function () { commit(name); } }),
        h('button', { text: 'Test connection', onclick: function () {
          var url = X.pending.base_url !== undefined && X.pending.base_url !== null ? X.pending.base_url : (body.base_url || (X.data.resolved.base_url || {}).value || '');
          var key = X.pending.api_key || '';
          result.textContent = 'Testing ' + url + '\u2026';
          PDC.api('/api/settings/models', { base_url: url, api_key: key, file: X.which, profile: name }).then(function (j) {
            if (!j.ok) { result.textContent = '\u2717 ' + j.error; return; }
            X.models = j.models;
            var dl = document.getElementById('modelOptions'); if (dl) { PDC.clear(dl); j.models.forEach(function (m) { dl.appendChild(h('option', { value: m })); }); }
            var want = X.pending.model || body.model;
            result.textContent = '\u2713 reachable \u2014 ' + j.models.length + ' model(s) (offered in the model box): ' + j.models.slice(0, 8).join(', ') +
              (want && j.models.indexOf(want) < 0 ? '\n\u26A0 "' + want + '" is not in that list.' : '');
            result.style.whiteSpace = 'pre-wrap';
          });
        } }),
        mkDefault));
  }

  // ----- named MCP servers -----------------------------------------------------------
  // [mcp_servers.<name>] tables (command/args for stdio, url for HTTP, plus
  // env/enabled/trusted). Every write goes to the user config; a project
  // file is accepted only after it is trusted (the server enforces §21).
  function loadMcp() {
    if (MCP.loading) return;
    MCP.loading = true; MCP.err = '';
    Promise.all([
      PDC.api('/api/mcp/servers'),
      MCP.recipes ? Promise.resolve({ ok: true, recipes: MCP.recipes }) : PDC.api('/api/mcp/recipes')
    ]).then(function (pair) {
      var j = pair[0], rj = pair[1];
      MCP.loading = false;
      if (j && j.ok) MCP.data = j;
      else MCP.err = (j && j.detail) || 'could not read the MCP servers';
      if (rj && rj.ok && Array.isArray(rj.recipes)) MCP.recipes = rj.recipes;
      render();
    }, function () {
      MCP.loading = false; MCP.err = 'The GUI server did not answer.'; render();
    });
  }
  function addMcpRecipe(recipeName) {
    if (!recipeName) return;
    PDC.api('/api/mcp/recipes/add', { name: recipeName, file: 'user' }).then(function (j) {
      if (!j || !j.ok) {
        PDC.toast((j && j.detail) || 'Could not add MCP recipe.', true);
        return;
      }
      MCP.data = j;
      MCP.test = {};
      var envNote = (j.env_keys && j.env_keys.length)
        ? (' Set ' + j.env_keys.join(', ') + ' in your environment.')
        : '';
      PDC.toast('Added MCP recipe "' + recipeName + '" (trusted = false).' + envNote);
      try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
      PDC.refreshState();
      render();
    }, function () { PDC.toast('The GUI server did not answer.', true); });
  }
  function mcpPayload(s, over) {
    return Object.assign({
      name: s.name, transport: s.transport, command: s.command,
      args: s.args || [], url: s.url, env: s.env || {},
      trusted: !!s.trusted, enabled: !!s.enabled,
      file: s.source || 'user'
    }, over || {});
  }
  function saveMcp(payload, okMsg) {
    return PDC.api('/api/mcp/servers', payload).then(function (j) {
      if (!j.ok) { PDC.toast(j.detail || 'could not save the MCP server', true); return j; }
      MCP.data = j; MCP.test = {};
      PDC.toast(okMsg || ('MCP server "' + (j.saved || payload.name) + '" saved.'));
      try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
      PDC.refreshState();
      render();
      return j;
    });
  }
  function testMcp(s) {
    MCP.testing[s.name] = true; render();
    PDC.api('/api/mcp/servers/test', mcpPayload(s)).then(function (j) {
      MCP.testing[s.name] = false;
      MCP.test[s.name] = j.ok ? j : { error: j.detail || 'test failed', tools: [] };
      render();
    }, function () {
      MCP.testing[s.name] = false;
      MCP.test[s.name] = { error: 'The GUI server did not answer.', tools: [] };
      render();
    });
  }
  function deleteMcp(s) {
    PDC.confirm('Delete MCP server "' + s.name + '" from the ' + (s.source === 'project' ? 'project' : 'user') + ' config?\n\nThe list of tools it exposes disappears with it; a .bak copy of the file is kept.', 'Delete it', true).then(function (ok) {
      if (!ok) return;
      PDC.api('/api/mcp/servers/delete', { name: s.name, file: s.source || 'user' }).then(function (j) {
        if (!j.ok) { PDC.toast(j.detail || 'could not delete it', true); return; }
        MCP.data = j; PDC.toast('MCP server "' + s.name + '" deleted.');
        PDC.refreshState(); render();
      });
    });
  }
  function openMcpEditor(existing) {
    var isNew = !existing;
    var s = existing || { name: '', transport: 'stdio', command: '',
                          args: [], url: '', env: {}, trusted: false,
                          enabled: true };
    var name = h('input', { type: 'text', value: s.name, disabled: !isNew,
      placeholder: 'e.g. docs', spellcheck: false });
    var transport = h('select', {}, [
      h('option', { value: 'stdio', text: 'stdio \u2014 command + args' }),
      h('option', { value: 'http', text: 'http \u2014 Streamable HTTP url' })]);
    transport.value = s.transport || 'stdio';
    var command = h('input', { type: 'text', value: s.command || '',
      class: 'grow', spellcheck: false, placeholder: 'e.g. python or npx' });
    var args = h('textarea', { spellcheck: false,
      placeholder: 'one argument per line, e.g.\n/path/to/server.py\n--stdio' });
    args.value = (s.args || []).join('\n');
    var url = h('input', { type: 'text', value: s.url || '', class: 'grow',
      spellcheck: false, placeholder: 'http://127.0.0.1:PORT/mcp' });
    var env = h('textarea', { spellcheck: false,
      placeholder: 'one per line:\nDOCS_TOKEN=...' });
    env.value = Object.keys(s.env || {}).map(function (k) {
      return k + '=' + s.env[k];
    }).join('\n');
    var trusted = h('input', { type: 'checkbox', checked: !!s.trusted });
    var enabled = h('input', { type: 'checkbox', checked: s.enabled !== false });
    var stdioBox = h('div', { class: 'form' },
      h('label', { text: 'Command' }), command,
      h('label', { text: 'Arguments (one per line)' }), args);
    var httpBox = h('div', { class: 'form' }, h('label', { text: 'URL' }), url);
    function paintTransport() {
      stdioBox.style.display = transport.value === 'stdio' ? '' : 'none';
      httpBox.style.display = transport.value === 'http' ? '' : 'none';
    }
    transport.addEventListener('change', paintTransport);
    paintTransport();
    var out = h('div', { class: 'note-box', style: 'margin-top:8px' });
    function parseEnv() {
      var obj = {};
      env.value.split(/\r?\n/).forEach(function (line) {
        line = line.trim();
        if (!line || line.charAt(0) === '#') return;
        var at = line.indexOf('=');
        if (at < 0) { obj[line] = ''; return; }
        obj[line.slice(0, at).trim()] = line.slice(at + 1).trim();
      });
      return obj;
    }
    function payload() {
      return { name: name.value.trim(), transport: transport.value,
               command: command.value.trim(),
               args: args.value.split(/\r?\n/).map(function (a) { return a.trim(); })
                 .filter(function (a) { return a; }),
               url: url.value.trim(), env: parseEnv(),
               trusted: trusted.checked, enabled: enabled.checked,
               file: s.source || 'user' };
    }
    var modal = null;
    var footer = [
      { label: 'Cancel' },
      { label: 'Test', onclick: function () {
        out.className = 'note-box';
        out.textContent = 'Starting the server and listing tools (5s budget)\u2026';
        PDC.api('/api/mcp/servers/test', payload()).then(function (j) {
          if (!j.ok) { out.className = 'note-box err'; out.textContent = j.detail || 'test failed'; return; }
          out.className = 'note-box';
          PDC.clear(out);
          out.appendChild(h('b', { text: j.tools && j.tools.length
            ? '\u2713 ' + j.tools.length + ' tool(s) from ' + j.name
            : '\u2717 no tools listed' }));
          (j.tools || []).forEach(function (t) {
            out.appendChild(h('div', { class: 'small-text' }, h('code', { text: t.name }),
              ' \u2014 ' + (t.description || '')));
          });
          if (j.error) out.appendChild(h('div', { class: 'muted small-text', text: j.error }));
        });
        return false;                    // keep the dialog open for the result
      } },
      { label: isNew ? 'Add server' : 'Save changes', primary: true,
        onclick: function () {
          var body = payload();
          if (!body.name) { PDC.toast('Give the server a name.', true); return false; }
          saveMcp(body, 'MCP server "' + body.name + '" saved.').then(function (j) {
            if (j.ok && modal) modal.close();
          });
          return false;
        } },
    ];
    var body = h('div', {},
      h('div', { class: 'form' },
        h('label', { text: 'Name' }), name,
        h('label', { text: 'Transport' }), transport),
      stdioBox, httpBox,
      h('div', { class: 'form' },
        h('label', { text: 'Environment (KEY=VALUE per line)' }), env,
        h('label', { class: 'chk' }, enabled, ' Enabled (disabled servers are not offered to the model)'),
        h('label', { class: 'chk' }, trusted,
          ' Trusted (when off, every tool call asks the permission broker first)')),
      h('div', { class: 'note-box small-text', style: 'margin-top:8px',
        text: 'Security: an MCP server is another program with its own privileges. trusted = false is the safe default \u2014 pedacito parks each tool call in the permission dialog until you allow it. The user config is written for new servers; a project .pedacito.toml is only accepted after you trust it.' }),
      out);
    modal = PDC.modal(isNew ? 'Add MCP Server' : 'Edit MCP Server \u2014 ' + s.name,
                      body, footer, { wide: true });
    setTimeout(function () { if (isNew) name.focus(); }, 30);
  }
  function loadCreds() {
    if (CRED.loading) return;
    CRED.loading = true; CRED.err = ''; render();
    PDC.api('/api/settings/credentials').then(function (j) {
      CRED.loading = false; CRED.loaded = true;
      if (!j || j.ok === false) { CRED.err = (j && (j.detail || j.error)) || 'could not load credentials'; CRED.data = null; }
      else CRED.data = j;
      render();
    }, function () { CRED.loading = false; CRED.err = 'could not reach the credentials endpoint'; render(); });
  }
  function credStatus(r) {
    if (r.kind === 'keyring') return '\uD83D\uDD11 Keyring';
    if (r.kind === 'env') return 'Env: ' + r.env;
    if (r.kind === 'missing_env') return 'Env: ' + r.env + ' (unset)';
    return 'Missing';
  }
  function credSave() {
    if (CRED.busy) return;
    var f = CRED.form;
    if (!String(f.id || '').trim()) { PDC.toast('Give the credential a name (e.g. deepseek:coding_plan).', true); return; }
    CRED.busy = true; CRED.err = ''; render();
    var payload = { id: f.id.trim(), provider: f.provider.trim(), label: f.label.trim(),
                    billing_mode: f.billing, store: f.store, file: 'user' };
    if (f.store === 'env') payload.api_key_env = f.env.trim();
    else payload.secret = f.secret;
    PDC.api('/api/settings/credentials', payload).then(function (j) {
      CRED.busy = false;
      if (!j || !j.ok) { CRED.err = (j && j.detail) || 'could not store the credential'; render(); return; }
      CRED.data = j; CRED.form = { id: '', provider: '', label: '', billing: 'payg', secret: '', env: '', store: 'keyring' };
      PDC.toast('Credential stored.');
      render();
    }, function () { CRED.busy = false; CRED.err = 'could not store the credential'; render(); });
  }
  function credTest(id) {
    if (CRED.testing[id]) return;
    CRED.testing[id] = true; CRED.test[id] = null; render();
    PDC.api('/api/settings/credentials/test', { id: id }).then(function (j) {
      CRED.testing[id] = false;
      CRED.test[id] = (j && (j.ok === true || j.resolved)) ? 'ok' : ('failed: ' + ((j && j.detail) || 'missing'));
      render();
    }, function () { CRED.testing[id] = false; CRED.test[id] = 'failed'; render(); });
  }
  function credDelete(id) {
    PDC.confirm('Delete credential "' + id + '"? Its keyring secret and its [credentials.<id>] table are removed (a .bak copy of the config is kept).', 'Delete', true).then(function (ok) {
      if (!ok) return;
      PDC.api('/api/settings/credentials/delete', { id: id }).then(function (j) {
        if (!j || !j.ok) { PDC.toast((j && j.detail) || 'could not delete', true); return; }
        CRED.data = j; PDC.toast('Credential deleted.');
        render();
      });
    });
  }
  function credRotate(id) {
    PDC.prompt ? PDC.prompt('New API key for "' + id + '" (stored in the OS keyring):', true).then(function (v) {
      if (v === null) return;
      PDC.api('/api/settings/credentials', { id: id, store: 'keyring', secret: v, file: 'user' }).then(function (j) {
        if (!j || !j.ok) { PDC.toast((j && j.detail) || 'could not rotate', true); return; }
        CRED.data = j; PDC.toast('Key rotated.');
        render();
      });
    }) : PDC.toast('Rotation needs the prompt helper.', true);
  }
  function credentialsTab() {
    if (!CRED.loaded && !CRED.loading) loadCreds();
    var box = h('div', {});
    box.appendChild(h('div', { class: 'note-box' },
      h('b', { text: t('settings.creds.title', null, 'Providers & API Keys') }),
      h('div', { class: 'small-text',
        text: t('settings.creds.help', null, 'Named credential slots (deepseek:coding_plan vs deepseek:payg) stored in the OS keyring or an environment variable. Keys are never written into config.toml; each slot keeps its own rate-limit cooldown and billing mode.') })));
    if (CRED.err) box.appendChild(h('div', { class: 'note-box err', text: CRED.err }));
    // Add / store form
    var f = CRED.form;
    var storeSel = h('select', {}, [['keyring', 'OS keyring'], ['env', 'Environment variable']].map(function (o) {
      return h('option', { value: o[0], text: o[1] });
    }));
    storeSel.value = f.store;
    storeSel.addEventListener('change', function () { f.store = storeSel.value; render(); });
    var billingSel = h('select', {}, (CRED.data && CRED.data.billing_modes || ['payg', 'token_plan', 'coding_plan', 'free']).map(function (b) {
      return h('option', { value: b, text: b });
    }));
    billingSel.value = f.billing;
    billingSel.addEventListener('change', function () { f.billing = billingSel.value; });
    function field(label, inp) {
      return h('div', {}, h('label', { text: label }), inp);
    }
    var idIn = h('input', { type: 'text', class: 'mono', value: f.id, autocomplete: 'off', spellcheck: false, placeholder: 'deepseek:coding_plan' });
    idIn.addEventListener('input', function () { f.id = idIn.value; });
    var provIn = h('input', { type: 'text', class: 'mono', value: f.provider, autocomplete: 'off', spellcheck: false, placeholder: 'deepseek / zai / gemini\u2026' });
    provIn.addEventListener('input', function () { f.provider = provIn.value; });
    var lblIn = h('input', { type: 'text', value: f.label, autocomplete: 'off', spellcheck: false, placeholder: 'Coding plan' });
    lblIn.addEventListener('input', function () { f.label = lblIn.value; });
    var secretIn = h('input', { type: 'password', class: 'mono', value: f.secret, autocomplete: 'off', placeholder: 'API key (keyring only)' });
    secretIn.addEventListener('input', function () { f.secret = secretIn.value; });
    var envIn = h('input', { type: 'text', class: 'mono', value: f.env, autocomplete: 'off', spellcheck: false, placeholder: 'DEEPSEEK_API_KEY' });
    envIn.addEventListener('input', function () { f.env = envIn.value; });
    box.appendChild(h('div', { class: 'form' },
      h('div', { class: 'row', style: 'gap:8px;flex-wrap:wrap' },
        field('id', idIn), field('provider', provIn), field('label', lblIn),
        field('billing mode', billingSel), field('store', storeSel)),
      f.store === 'env' ? field('env var', envIn) : field('API key', secretIn),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', { class: 'primary', text: CRED.busy ? 'Storing\u2026' : 'Store key', disabled: CRED.busy, onclick: credSave }))));
    // List
    if (CRED.loading) { box.appendChild(h('div', { class: 'tip', text: 'Loading credentials\u2026' })); return box; }
    var rows = (CRED.data && CRED.data.credentials) || [];
    if (!rows.length) {
      box.appendChild(h('div', { class: 'tip', text: t('settings.creds.empty', null, 'No named credentials yet. Store a key above to keep it out of config.toml.') }));
      return box;
    }
    rows.forEach(function (r) {
      var test = CRED.testing[r.id] ? 'Testing\u2026' : (CRED.test[r.id] || 'Test');
      var card = h('div', { class: 'note-box', style: 'margin-bottom:10px' });
      card.appendChild(h('div', { class: 'row' },
        h('b', { class: 'mono', text: r.id }),
        r.label ? h('span', { class: 'tag', text: r.label }) : null,
        h('span', { class: 'tag' + (r.kind === 'missing' ? ' err' : ''), text: credStatus(r) }),
        h('span', { class: 'muted small-text', text: 'billing: ' + (r.billing_mode || 'payg') }),
        h('span', { class: 'grow' })));
      card.appendChild(h('div', { class: 'row', style: 'margin-top:6px' },
        h('button', { class: 'small', text: test, disabled: !!CRED.testing[r.id], onclick: function () { credTest(r.id); } }),
        h('button', { class: 'small', text: 'Rotate', onclick: function () { credRotate(r.id); } }),
        h('button', { class: 'small danger', text: 'Delete', onclick: function () { credDelete(r.id); } })));
      if (CRED.test[r.id] && CRED.test[r.id] !== 'ok') {
        card.appendChild(h('div', { class: 'muted small-text', text: CRED.test[r.id] }));
      }
      box.appendChild(card);
    });
    return box;
  }

  function mcpTab() {
    if (!MCP.data && !MCP.loading) loadMcp();
    var box = h('div', {});
    box.appendChild(h('div', { class: 'note-box' },
      h('b', { text: 'Named MCP servers' }),
      h('div', { class: 'small-text',
        text: 'Each [mcp_servers.<name>] table adds one external tool server. Gather injects only the tools that match the current task, and every call goes through the mcp_call action. Servers are written to the user config; a project file needs trust first.' })));
    if (MCP.err) box.appendChild(h('div', { class: 'note-box err', text: MCP.err }));
    if (MCP.loading || !MCP.data) {
      box.appendChild(h('div', { class: 'tip', text: 'Loading the MCP servers\u2026' }));
      return box;
    }
    var servers = MCP.data.servers || [];
    var recipes = MCP.recipes || [];
    var recipeSel = h('select', { id: 'mcpRecipeSelect', title: t('settings.mcp.recipe_title', null, 'Curated offline MCP recipes (trusted = false)') },
      h('option', { value: '', text: t('settings.mcp.recipe_pick', null, '+ Add from Recipe\u2026') }));
    recipes.forEach(function (r) {
      recipeSel.appendChild(h('option', { value: r.name, text: r.name + ' \u2014 ' + r.label }));
    });
    var addRecipeBtn = h('button', {
      class: 'small', id: 'mcpRecipeAddBtn',
      text: t('settings.mcp.recipe_add', null, 'Add Recipe'),
      onclick: function () { if (recipeSel.value) addMcpRecipe(recipeSel.value); }
    });
    box.appendChild(h('div', { class: 'row', style: 'margin:10px 0;flex-wrap:wrap;gap:6px' },
      h('button', { class: 'primary', text: '+ Add MCP server\u2026', onclick: function () { openMcpEditor(null); } }),
      recipeSel,
      addRecipeBtn,
      h('button', { class: 'small', text: 'Refresh tools', onclick: function () { MCP.data = null; MCP.loading = false; loadMcp(); } }),
      h('span', { class: 'muted small-text grow',
        text: MCP.data.enabled ? (servers.length + ' server(s) configured') : 'enable_mcp = false: named servers are off' }),
      h('span', { class: 'mono muted small-text', text: MCP.data.user_config || '' })));
    if (!servers.length) {
      box.appendChild(h('div', { class: 'tip', text: 'No named MCP servers yet. Add one above; a stdio server needs a command and args, an HTTP server needs its url.' }));
      return box;
    }
    servers.forEach(function (s) {
      var tools = (s.tools || []);
      var test = MCP.test[s.name];
      var card = h('div', { class: 'note-box', style: 'margin-bottom:10px' });
      card.appendChild(h('div', { class: 'row' },
        h('b', { text: s.name }),
        h('span', { class: 'tag', text: s.transport }),
        h('span', { class: 'tag' + (s.trusted ? ' act' : ''), text: s.trusted ? 'trusted' : 'asks permission' }),
        h('span', { class: 'tag', text: s.source === 'project' ? 'project config' : 'user config' }),
        h('span', { class: 'grow' }),
        h('button', { class: 'small', text: 'Edit', onclick: function () { openMcpEditor(s); } }),
        h('button', { class: 'small', text: MCP.testing[s.name] ? 'Testing\u2026' : 'Test', disabled: !!MCP.testing[s.name], onclick: function () { testMcp(s); } }),
        h('button', { class: 'small danger', text: 'Delete', onclick: function () { deleteMcp(s); } })));
      card.appendChild(h('div', { class: 'mono small-text', style: 'margin-top:4px',
        text: s.transport === 'http' ? ('url: ' + s.url)
          : ('command: ' + s.command + (s.args && s.args.length ? ' ' + s.args.join(' ') : '')) }));
      if (s.env && Object.keys(s.env).length) {
        card.appendChild(h('div', { class: 'muted small-text',
          text: 'env: ' + Object.keys(s.env).join(', ') }));
      }
      card.appendChild(h('div', { class: 'row', style: 'margin-top:6px' },
        h('label', { class: 'chk' }, h('input', { type: 'checkbox', checked: !!s.enabled,
          onchange: function (e) { saveMcp(mcpPayload(s, { enabled: e.target.checked }), 'MCP server ' + s.name + ' ' + (e.target.checked ? 'enabled' : 'disabled') + '.'); } }), 'enabled'),
        h('label', { class: 'chk' }, h('input', { type: 'checkbox', checked: !!s.trusted,
          onchange: function (e) { saveMcp(mcpPayload(s, { trusted: e.target.checked }), 'MCP server ' + s.name + ' ' + (e.target.checked ? 'trusted' : 'now asks permission for every call') + '.'); } }),
          'trusted \u2014 untrusted servers prompt for permission on every tool call')));
      card.appendChild(h('div', { class: 'small-text', style: 'margin-top:6px' },
        tools.length ? ('Tools: ' + tools.map(function (t) { return t.name; }).join(', '))
                     : 'No tools listed (the server may be down, slow, or expose none).'));
      if (test) {
        card.appendChild(h('div', { class: 'small-text' + (test.error ? ' err' : ''), style: 'margin-top:4px',
          text: (test.tools && test.tools.length ? '\u2713 ' + test.tools.length + ' tool(s): ' + test.tools.map(function (t) { return t.name; }).join(', ') : '\u2717 ' + (test.error || 'no tools')) }));
      }
      box.appendChild(card);
    });
    return box;
  }

  // ----- auto-tune universal settings -------------------------------------------
  // Four questions, one deterministic backend computation (no LLM call):
  // /api/settings/autotune previews the recommendation, and only "Apply"
  // writes the changes into the user config as [universal] values.
  var TUNE_Q = [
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
      ['hosted', 'frontier / hosted model']],
    ],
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
      ['dual24_16', 'Dual-GPU \u2014 24 GB architect + 16 GB Scout on a second port']]]
  ];

  function tunePayload(extra) {
    return { hardware: TUNE.hardware, model: TUNE.model,
             codebase: TUNE.codebase, priority: TUNE.priority,
             dual_gpu: TUNE.dual_gpu, ...(extra || {}) };
  }

  function pairFromAutotune(rec) {
    var current = (file().settings || {});
    var names = Object.keys(file().profiles || {});
    var architect = (X.data.active_profile && names.indexOf(X.data.active_profile) >= 0)
      ? X.data.active_profile : (current.default_profile || '');
    if (!architect) { PDC.toast('Pick an architect profile first.', true); return; }
    var spec = rec.scout_spec || {};
    PDC.api('/api/settings/scout', {
      architect: architect, scout: rec.suggested_scout_name || 'scout',
      create_scout: true, scout_base_url: spec.base_url,
      scout_model: spec.model, scout_vram_gb: spec.vram_gb,
      scout_tier: spec.tier
    }).then(function (j) {
      if (!j.ok) { PDC.toast(j.detail || 'could not create the scout', true); return; }
      X.data = j; PAIR.msg = 'Paired ' + j.scout.architect + ' + ' + j.scout.scout + '.';
      PDC.toast('Scout + Architect pairing saved.');
      PDC.refreshState(); render();
    });
  }

  function autotuneTab() {
    var box = h('div', {});
    box.appendChild(h('div', { class: 'note-box' },
      h('b', { text: 'Auto-Tune Universal Settings' }),
      h('div', { class: 'small-text', text: 'Answer four questions and pedacito computes the universal budgets and editing guard rails that fit that machine: read and gather sizes, step and call caps, answer verification, the incremental edit loop. Nothing is written until you press Apply, and the current file is kept as a .bak copy.' })));
    var form = h('div', { class: 'form' });
    TUNE_Q.forEach(function (q) {
      var sel = h('select', {}, q[2].map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      sel.value = TUNE[q[0]];
      sel.addEventListener('change', function () { TUNE[q[0]] = sel.value; TUNE.result = null; });
      form.appendChild(h('label', { text: q[1] }));
      form.appendChild(sel);
    });
    var run = h('button', { class: 'primary', text: TUNE.busy ? 'Computing\u2026' : (TUNE.result ? 'Update preview' : 'Preview recommendation'), disabled: TUNE.busy, onclick: function () {
      TUNE.busy = true; TUNE.err = ''; render();
      PDC.api('/api/settings/autotune', tunePayload())
        .then(function (j) {
          TUNE.busy = false;
          if (!j.ok) { TUNE.err = j.detail || 'the server refused the request'; TUNE.result = null; }
          else TUNE.result = j;
          render();
        });
    } });
    box.appendChild(form);
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' }, run,
      h('span', { class: 'muted small-text grow', text: 'pure arithmetic \u2014 the preview costs no tokens and touches no file' })));
    if (TUNE.err) box.appendChild(h('div', { class: 'note-box err', text: TUNE.err }));
    if (!TUNE.result) return box;
    var rows = TUNE.result.changes || [];
    var changed = rows.filter(function (r) { return String(r.value) !== String(r.current); });
    var table = h('table', { class: 'tune-table' },
      h('thead', {}, h('tr', {}, h('th', { text: 'setting' }), h('th', { text: 'current' }),
        h('th', { text: 'recommended' }), h('th', { text: 'why' }))),
      h('tbody', {}, rows.map(function (r) {
        var diff = String(r.value) !== String(r.current);
        return h('tr', { class: diff ? 'diff' : 'same' },
          h('td', { class: 'mono small-text', text: r.key }),
          h('td', { class: 'mono small-text muted', text: String(r.current) }),
          h('td', { class: 'mono small-text', text: String(r.value) }),
          h('td', { class: 'small-text muted', text: r.reason }));
      })));
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin:10px 0 4px',
      text: changed.length ? changed.length + ' of ' + rows.length + ' settings would change:'
                           : 'Your universal settings already match this recommendation.' }));
    box.appendChild(table);
    box.appendChild(h('div', { class: 'row', style: 'margin-top:12px' },
      h('button', { class: 'primary', text: 'Apply Recommended Universal Settings', disabled: !changed.length, onclick: function () {
        PDC.confirm('Write these ' + changed.length + ' universal settings into the user config?\n\nThe file as it stands is kept as config.toml.bak first. Profile-level overrides keep winning over these values.', 'Apply it').then(function (ok) {
          if (!ok) return;
          TUNE.busy = true; render();
          PDC.api('/api/settings/autotune', tunePayload({ apply: true }))
            .then(function (j) {
              TUNE.busy = false;
              if (!j.ok) { TUNE.err = j.detail || 'the server refused the request'; render(); return; }
              if (j.payload) { X.data = j.payload; X.pending = {}; }
              TUNE.result = null;   // re-preview to confirm the new "current" column
              render();
              PDC.toast('Universal settings applied (' + (j.changes || []).length + ' written).');
              PDC.refreshState();
            });
        });
      } }),
      h('span', { class: 'muted small-text grow', text: changed.length ? 'applies the rows above to [universal] in ' + (file().path || 'the user config') : 'nothing to apply' })));
    if (TUNE.result.dual_gpu) {
      var rec = TUNE.result.dual_gpu;
      box.appendChild(h('div', { class: 'note-box', style: 'margin-top:12px' },
        h('b', { text: 'Dual-GPU pairing recommended: 24 GB architect + ' + rec.scout_vram_gb + ' GB Scout' }),
        h('div', { class: 'small-text', text: rec.reason }),
        h('div', { class: 'row', style: 'margin-top:8px' },
          h('button', { class: 'primary', text: 'Create starter Scout & pair\u2026', onclick: function () { pairFromAutotune(rec); } }),
          h('span', { class: 'muted small-text grow',
            text: 'writes [profiles.' + (rec.suggested_scout_name || 'scout') + '] on ' + (rec.scout_spec || {}).base_url + ' and sets default_profile + scout_profile in one edit' }))));
    }
    return box;
  }

  // ----- updates ---------------------------------------------------------------------
  // R5.2: GET /api/update is the last known answer (cache included);
  // POST /api/update/check is the synchronous manual check, which bypasses
  // the 24 h cache. With the opt-out set the server answers "disabled"
  // without a network call, so the button stays disabled and the reason is
  // on screen.
  function loadUpdateState() {
    if (UPD.busy) return;
    UPD.busy = true;
    PDC.api('/api/update').then(function (j) {
      UPD.busy = false; UPD.loaded = true; UPD.data = j; UPD.err = ''; render();
    }, function () {
      UPD.busy = false; UPD.loaded = true;
      UPD.err = 'The GUI server did not answer.';
      render();
    });
  }

  function checkUpdateNow() {
    UPD.busy = true; UPD.err = ''; render();
    PDC.api('/api/update/check', {}).then(function (j) {
      UPD.busy = false; UPD.loaded = true;
      UPD.data = UPD.data || {};
      if (j && j.update) {
        UPD.data.update = j.update;
        if (j.update.detail === 'disabled') UPD.data.check_for_updates = false;
      }
      render();
      PDC.refreshState();              // the banner reads the same notice
    }, function () {
      UPD.busy = false; UPD.err = 'The GUI server did not answer.'; render();
    });
  }

  function checkedAtText(sec) {
    if (!sec) return '';
    try { return new Date(sec * 1000).toLocaleString(); }
    catch (e) { return ''; }
  }

  function updatesTab() {
    if (!UPD.loaded && !UPD.busy) loadUpdateState();
    var data = UPD.data || {};
    var info = data.update || null;
    var enabled = data.check_for_updates !== false;
    var installed = (info && info.current) || data.current || 'unknown';
    var latest = (!enabled || !(info && info.ok)) ? '\u2014' : info.latest;
    var when = checkedAtText(info && info.checked_at);
    var source;
    if (!enabled) {
      source = 'Update checks are disabled, so no answer was requested (no network call).';
    } else if (!info) {
      source = 'No check has landed in this session yet.';
    } else if (info.detail === 'offline') {
      source = 'PyPI was unreachable (offline); nothing was changed.';
    } else if (info.detail === 'disabled') {
      source = 'Update checks are disabled, so no answer was requested (no network call).';
    } else if (info.ok && info.cached) {
      source = '24 h cache' + (when ? ' \u2014 checked ' + when : '') + '.';
    } else if (info.ok) {
      source = 'fresh check' + (when ? ' \u2014 checked ' + when : '') + '.';
    } else {
      source = 'No answer yet.';
    }
    var status;
    if (!enabled) {
      status = 'Enable check_for_updates to see whether a newer release exists.';
    } else if (info && info.ok && info.update_available) {
      status = 'Pedacito v' + info.latest + ' is available \u2014 you have ' + installed + '.';
    } else if (info && info.ok) {
      status = 'You are up to date.';
    } else if (info && info.detail === 'offline') {
      status = 'Could not reach PyPI. Try again when online.';
    } else {
      status = 'Run a manual check to compare with the latest release.';
    }
    return h('div', {},
      h('div', { class: 'note-box' },
        h('b', { text: 'Release updates' }),
        h('div', { class: 'small-text',
          text: 'The manual check asks the public PyPI metadata for pedacito now (one anonymous GET, 2 s timeout) and stores the answer in the same 24 h cache the startup check uses. The Update banner reads the same notice.' })),
      ((X && X.data && X.data.show_update_reminder !== false) && !(info && info.ok && info.update_available))
        ? h('div', { class: 'note-box small-text', style: 'margin-top:8px;display:flex;align-items:center;gap:8px;flex-wrap:wrap' },
            h('span', { class: 'grow', text: t('gui.update.active_dev_tip', null,
              'Tip: Pedacito is in active development with frequent bug fixes and updates \u2014 run `pedacito update` regularly to stay current.') }),
            h('button', { class: 'small', text: UPD.busy ? t('gui.update.checking', null, 'Checking\u2026') : t('gui.update.check_btn', null, 'Check for updates'),
              disabled: !enabled || UPD.busy, onclick: checkUpdateNow }))
        : null,
      !enabled ? h('div', { class: 'note-box' },
        h('b', { text: 'Update checks are turned off' }),
        h('div', { class: 'small-text',
          text: 'check_for_updates = false is set in the user config (or PEDACITO_CHECK_FOR_UPDATES=false is exported). No network call is made and no upgrade command can start while this is off. Set check_for_updates = true in [universal] (or remove the environment override), then reopen Settings.' })) : null,
      h('div', { class: 'form', style: 'margin-top:10px' },
        h('label', { text: 'Installed' }), h('div', { class: 'mono', text: installed }),
        h('label', { text: 'Latest' }), h('div', { class: 'mono', text: latest }),
        h('label', { text: 'Answer source' }), h('div', { class: 'small-text', text: source })),
      h('div', { class: 'row', style: 'margin-top:12px' },
        h('button', { class: 'primary', text: UPD.busy ? 'Checking\u2026' : 'Check for updates',
          disabled: !enabled || UPD.busy,
          title: enabled ? 'ask PyPI now, bypassing the 24 h cache' : 'update checks are disabled',
          onclick: checkUpdateNow }),
        h('span', { class: 'muted small-text grow', text: status })),
      info && enabled && info.ok && info.update_available && info.instructions
        ? h('div', { class: 'note-box', style: 'margin-top:10px' },
            h('b', { text: 'Upgrade' }),
            h('div', { class: 'small-text', text: info.instructions }))
        : null,
      UPD.err ? h('div', { class: 'note-box err', text: UPD.err }) : null,
      depsSection());
  }
  // pedacito.deps: live status via GET /api/deps and a confirmation-gated
  // install via POST /api/deps/install. Nothing installs until the user
  // confirms the exact argv list; a Preview button shows the command dry-run.
  function loadDeps() {
    if (DEPS.busy) return;
    DEPS.busy = true;
    PDC.api('/api/deps').then(function (j) {
      DEPS.busy = false; DEPS.loaded = true;
      DEPS.data = j && j.extras ? j.extras : []; DEPS.err = ''; render();
    }, function () {
      DEPS.busy = false; DEPS.loaded = true;
      DEPS.err = 'The GUI server did not answer.'; render();
    });
  }

  function installExtra(name) {
    var status = DEPS.data.filter(function (s) { return s.name === name; })[0] || {};
    var argv = (status.install_argv || []).join(' ');
    PDC.confirm(
      'Install the \u201c' + name + '\u201d extra?\n\nRuns:\n  ' + argv +
      '\n\nThis downloads and installs ' + (status.packages || []).join(', ') +
      ' into the ' + (status.install_method || 'pip') + ' environment.',
      'Install', true).then(function (ok) {
        if (!ok) return;
        DEPS.installing = name; DEPS.err = ''; render();
        PDC.api('/api/deps/install', { name: name, confirm: true }).then(function (j) {
          DEPS.installing = '';
          if (j && j.ok) { DEPS.data = null; loadDeps(); PDC.toast('Installed \u201c' + name + '\u201d.'); }
          else { DEPS.err = (j && (j.detail || j.error)) || ('Install of \u201c' + name + '\u201d failed.'); render(); }
        }, function () { DEPS.installing = ''; DEPS.err = 'The GUI server did not answer.'; render(); });
      });
  }

  function previewExtra(name) {
    var status = DEPS.data.filter(function (s) { return s.name === name; })[0] || {};
    PDC.api('/api/deps/install', { name: name, dry_run: true }).then(function (j) {
      PDC.modal('Preview install \u2014 ' + name,
        h('div', { class: 'note-box mono', text: (j && j.argv ? j.argv.join(' ') : (j && j.detail) || 'no command') }),
        [{ label: t('common.close', null, 'Close') }]);
    });
  }

  function depsSection() {
    if (!DEPS.loaded && !DEPS.busy) loadDeps();
    var extras = DEPS.data || [];
    var rows = extras.map(function (s) {
      var installed = s.installed;
      var line = installed
        ? (s.version ? s.version : 'installed')
        : 'not installed';
      return h('div', { class: 'prow' },
        h('div', { class: 'prow-main' },
          h('div', { class: 'prow-head' },
            h('b', { class: 'prow-name', text: s.name }),
            h('span', { class: 'tag ' + (installed ? 'act' : ''), text: installed ? 'installed' : 'not installed' })),
          h('div', { class: 'prow-sub mono ellip', text: (s.packages || []).join(', '), title: (s.packages || []).join(', ') }),
          h('div', { class: 'prow-cal small-text muted',
            text: 'install: ' + (s.install_argv || []).join(' ') })),
        h('span', { class: 'prow-actions' },
          h('button', { class: 'small', text: 'Preview', title: 'show the install command without running it',
            onclick: function () { previewExtra(s.name); } }),
          installed
            ? h('button', { class: 'small ghost', disabled: true, text: 'Installed' })
            : h('button', { class: 'small primary', text: DEPS.installing === s.name ? 'Installing\u2026' : 'Install',
                disabled: DEPS.installing !== '',
                title: 'install ' + (s.packages || []).join(', '),
                onclick: function () { installExtra(s.name); } })));
    });
    return h('div', { style: 'margin-top:16px' },
      h('div', { class: 'note-box' },
        h('b', { text: 'Optional extras' }),
        h('div', { class: 'small-text',
          text: 'Vision (Pillow), Browser (Playwright) and Keyring are optional packages. Installing one runs ' +
            (extras[0] ? extras[0].install_method : 'pip') + ' with the command shown; nothing runs until you confirm.' })),
      h('div', { style: 'margin-top:8px' }, rows),
      DEPS.err ? h('div', { class: 'note-box err', text: DEPS.err }) : null);
  }

  // ----- all settings ----------------------------------------------------------------
  // Optional CPU semantic router (pedacito[router]): an enable switch, the
  // model picker, the confidence threshold, and whether the package is
  // installed. Each change goes through the same validated /api/settings/set
  // path as every other user setting.
  function routerCard(d) {
    var sr = (d && d.semantic_router) || {};
    var saveRouter = function (changes) {
      save({ file: 'user', profile: null, changes: changes, removes: [] }, '/api/settings/set',
        t('settings.router.saved', null, 'Semantic router settings saved.'));
    };
    var chk = h('input', { type: 'checkbox', checked: !!sr.enabled,
      onchange: function (e) { saveRouter({ semantic_router_enabled: !!e.target.checked }); } });
    var models = (sr.models || []).slice();
    if (sr.model && models.indexOf(sr.model) < 0) models.unshift(sr.model);
    var sel = h('select', { class: 'small', title: t('settings.router.model_hint', null, 'Model2vec weights used by the router.'),
      onchange: function (e) { saveRouter({ semantic_router_model: e.target.value }); } },
      models.map(function (m) { return h('option', { value: m, text: m }); }));
    sel.value = sr.model || '';
    var thr = h('input', { type: 'number', min: '0', max: '1', step: '0.05', class: 'small', style: 'width:5em',
      value: String(sr.threshold != null ? sr.threshold : 0.65),
      title: t('settings.router.threshold_hint', null, 'Minimum confidence (0.0 to 1.0) for a semantic verdict to win.'),
      onchange: function (e) {
        var v = Number(e.target.value);
        if (!isFinite(v)) { e.target.value = String(sr.threshold != null ? sr.threshold : 0.65); return; }
        saveRouter({ semantic_router_threshold: Math.min(1, Math.max(0, v)) });
      } });
    var pkg = sr.router_available
      ? h('span', { class: 'badge', text: t('settings.router.installed', null, 'package installed') })
      : h('span', { class: 'badge', text: t('settings.router.missing', null, 'package not installed') + ' \u2014 ' + (sr.install_hint || "pip install 'pedacito[router]'") });
    return h('section', { class: 'note-box', style: 'margin:0 0 10px' },
      h('div', { class: 'row small-text', style: 'gap:8px;flex-wrap:wrap;align-items:center' },
        h('b', { text: t('settings.router.title', null, 'Semantic router (CPU, optional)') }),
        pkg),
      h('div', { class: 'muted small-text', style: 'margin:4px 0 8px',
        text: t('settings.router.help', null, 'Off by default. When on, a small CPU embedding model helps choose the chat route and specialist tag after the built-in guards. Missing or unsure answers fall back to the heuristic; nothing is sent to a model server.') }),
      h('div', { class: 'row small-text', style: 'gap:10px;flex-wrap:wrap;align-items:center' },
        h('label', { class: 'chk' }, chk, ' ', t('settings.router.enabled', null, 'Use the semantic router')),
        h('span', { class: 'muted', text: t('settings.router.model', null, 'Model') + ':' }), sel,
        h('span', { class: 'muted', text: t('settings.router.threshold', null, 'Threshold') + ':' }), thr));
  }

  function allTab() {
    var f = file();
    var targets = [['', 'Global (every profile)']].concat(Object.keys(f.profiles || {}).sort().map(function (n) { return [n, 'Profile: ' + n]; }));
    var targetSel = h('select', {}, targets.map(function (t) { return h('option', { value: t[0], text: t[1] }); }));
    targetSel.value = X.target;
    targetSel.addEventListener('change', function () { X.target = targetSel.value; X.pending = {}; render(); });
    var search = h('input', { type: 'text', placeholder: t('settings.search_ph', null, 'search settings\u2026'), value: X.search, class: 'grow' });
    var holder = h('div');
    var saveBtn = h('button', { id: 'savePending', class: 'primary', text: t('settings.no_changes', null, 'No changes'), disabled: true, onclick: function () { commit(X.target || null); } });
    var cur = X.target ? (f.profiles[X.target] || {}) : (f.settings || {});
    function fill() {
      PDC.clear(holder);
      var q = search.value.trim().toLowerCase(), groups = {}, order = [];
      X.data.schema.forEach(function (it) {
        if (q && (it.name + ' ' + it.help + ' ' + it.group).toLowerCase().indexOf(q) < 0) return;
        if (!groups[it.group]) { groups[it.group] = []; order.push(it.group); }
        groups[it.group].push(it);
      });
      order.forEach(function (g) {
        var det = h('details', { class: 'setgrp', open: !!q || order.length === 1 || g === 'Server connection' }, h('summary', { text: g + ' (' + groups[g].length + ')' }));
        groups[g].forEach(function (it) {
          var set = cur[it.name];
          var res = X.data.resolved[it.name] || {};
          var cal = X.target ? calibratedChoice(it.name) : null;
          var src = set !== undefined ? 'set here'
            : (cal ? cal.label
               : ((res.source || 'default').replace(/\s*\(.*$/, '') || 'default'));
          var row = h('div', { class: 'set-row' });
          row.appendChild(h('span', { class: 'name', text: it.name, title: it.help }));
          var pending = pendingFor(it.name);
          var shown = pending !== undefined ? (pending === null ? undefined : pending)
            : (X.target ? set : universalValue(it));
          // "inherit" is a profile-override concept only: the global layer is
          // the top of the user config and always shows a concrete value.
          row.appendChild(control(it, shown, function (v) { setPending(it.name, v, row); },
                                  placeholderFor(it), X.target ? inheritLabel(it) : null));
          // A stored secret gets an explicit Clear button so the user never
          // has to guess that emptying the masked box removes the key.
          if (it.secret && secretSetHere(it.name, X.target)) {
            row.appendChild(h('button', {
              class: 'small danger', type: 'button',
              text: t('settings.secret.clear', null, 'Clear'),
              title: t('settings.secret.clear_title', null, 'Remove this stored key'),
              onclick: function () { setPending(it.name, null, row); fill(); }
            }));
          }
          row.appendChild(h('span', { class: 'src', text: src }));
          if (it.help) row.appendChild(h('div', { class: 'set-help', text: it.help.length > 260 ? it.help.slice(0, 257) + '\u2026' : it.help }));
          det.appendChild(row);
        });
        holder.appendChild(det);
      });
      if (!order.length) holder.appendChild(h('div', { class: 'tip', text: 'No setting matches.' }));
    }
    search.addEventListener('input', function () { X.search = search.value; fill(); });
    fill();
    if (X.focusSearch) {
      X.focusSearch = false;
      setTimeout(function () { search.focus(); search.select(); }, 30);
    }
    return h('div', {}, routerCard(X.data), h('div', { class: 'row', style: 'margin-bottom:8px' }, h('span', { class: 'muted', text: 'Apply to:' }), targetSel, search, saveBtn),
      h('div', { class: 'muted small-text', style: 'margin-bottom:6px', text: X.target
        ? 'A blank box means "not set here" \u2014 the profile inherits the universal value the control names (the badge on the right says where each value comes from). Clearing a box removes the override from the file.'
        : 'Universal settings always show the value that applies (the file\u0027s own value, else the effective one, else the built-in default \u2014 the badge on the right says which). Clearing a box removes the key from the file and restores the default.' }), holder);
  }

  // ----- raw ---------------------------------------------------------------------------
  function rawTab() {
    var f = file();
    var ta = h('textarea', { id: 'rawText', spellcheck: false, value: f.text || '' });
    var msg = h('div', { class: 'muted small-text', style: 'margin-top:6px', text: 'Saved edits are checked with the same rules the loader uses; the previous file is kept as ' + (f.path || '') + '.bak.' });
    return h('div', {}, ta, msg, h('div', { class: 'row', style: 'margin-top:8px' },
      h('button', { class: 'primary', text: picardText('Validate & save'), title: picardTitle('Validate & save') || null, onclick: function () { save({ file: X.which, text: ta.value }, '/api/settings/raw', 'Config file saved.'); } }),
      h('button', { text: 'Revert', onclick: function () { ta.value = f.text || ''; } })),
      resetBox());
  }

  // ----- reset to the recommended baseline ---------------------------------------------
  function resetBox() {
    return h('div', { class: 'reset-box' },
      h('b', { text: 'Reset to baseline defaults' }),
      h('div', { class: 'small-text', text: 'Start over from the settings pedacito recommends for a local GPU: every profile and every hand-edited value in the user config is removed, the tuned defaults are written back, and the file you have now is kept as config.toml.reset.<date>.bak. Project settings are not touched.' }),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', { class: 'danger small', disabled: X.which !== 'user', onclick: function () {
          PDC.confirm('Reset the user config to the recommended baseline?\n\nAll profiles are removed and your current settings are replaced by the defaults pedacito recommends for a local GPU. The file as it stands is saved first as config.toml.reset.<date>.bak, so this can be undone.', 'Reset it', true).then(function (ok) {
            if (!ok) return;
            PDC.api('/api/settings/reset', {}).then(function (j) {
              if (!j.ok) { PDC.toast(j.detail || 'could not reset', true); return; }
              X.data = j; X.which = 'user'; X.profile = ''; X.pending = {}; pickDefaults(); render();
              PDC.toast('Reset done. Backup: ' + (j.backup || ''));
              try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
              PDC.refreshState();
            });
          });
        } }, 'Reset to baseline defaults'),
        X.which !== 'user' ? h('span', { class: 'muted small-text', text: 'switch to the user config to reset it' }) : null));
  }
})();
