// WP-9900 Slice 2B: Essential Settings layering. The default Settings view is
// four calm sections (Models & Rates, Capability Preset, Spend Limit,
// Language & Theme); every granular knob stays in settings.js behind the
// single Show Advanced Settings toggle, so nothing is removed. This module is
// context-injected from settings.js (it never imports settings.js, which owns
// the X state) to keep settings.js under its modularization LOC budget.
import { PDC } from '../app.js';
import {
  currentCalibration, calChips, calLine, calTitle, profileCalibrating,
  hostedRescanButton, openHostedDialog,
  isPlaceholderProfile, placeholderProfileRow,
} from './settings_providers.js';
import {
  benchmarkEvidenceForProfile, benchmarkEvidenceInfo,
  benchmarkEvidenceChip, benchmarkEvidenceLine,
} from './settings_bench_cost.js';

var h = function () { return PDC.h.apply(PDC, arguments); };
var t = function (key, vars, fb) {
  return (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
};

  // The five capability booleans behind the presets (schema.py). A manual
  // edit to any of them in the Advanced view must show Custom honestly.
  var PRESET_KEYS = ['allow_write', 'allow_shell', 'allow_browser',
    'allow_screenshots', 'allow_subagents'];
  var PRESETS = [
    { id: 'read-only', fields: { allow_write: false, allow_shell: false,
      allow_browser: false, allow_screenshots: false } },
    { id: 'standard', fields: { allow_write: true, allow_shell: true,
      allow_browser: false, allow_screenshots: false } },
    { id: 'full-dev', fields: { allow_write: true, allow_shell: true,
      allow_browser: true, allow_screenshots: true, allow_subagents: true } },
  ];

  function presetLabel(id, fallback) {
    if (id === 'read-only') return t('settings.preset.read_only', null, fallback || 'Read-only');
    if (id === 'standard') return t('settings.preset.standard', null, fallback || 'Standard Coding');
    if (id === 'full-dev') return t('settings.preset.full_dev', null, fallback || 'Full Dev + Browser');
    return t('settings.preset.custom', null, fallback || 'Custom');
  }
  function presetDesc(id) {
    if (id === 'read-only') return t('settings.preset.desc.read_only', null,
      'Look, but do not touch: no file writes, no shell commands, no browser or screenshots. Safest mode for untrusted tasks and read-only reviews.');
    if (id === 'standard') return t('settings.preset.desc.standard', null,
      'Everyday coding: file edits go through the Diff Review prompt and shell commands need approval; no browser or screenshots.');
    return t('settings.preset.desc.full_dev', null,
      'Everything on: prompted writes, approved shell, plus browser, screenshots and subagents for autonomous end-to-end work.');
  }

  // Effective value of one capability boolean: pending edit wins (a manual
  // Advanced edit must never be clobbered), then the file, then the resolved
  // payload, then the schema default.
  function capFieldValue(ctx, X, key) {
    var pend = X.pending ? X.pending[key] : undefined;
    if (pend !== undefined && pend !== null) return !!pend;
    var f = ctx.file() || {};
    var g = (f.settings || {})[key];
    if (g !== undefined) return !!g;
    var r = ((X.data && X.data.resolved) || {})[key];
    if (r && r.value !== undefined && r.value !== null) return !!r.value;
    var item = ctx.schemaItem(key);
    return !!(item && item.default);
  }
  function pendingCapabilityEdit(X) {
    return PRESET_KEYS.some(function (k) {
      return X.pending && X.pending[k] !== undefined;
    });
  }
  // Prefer the backend's capability_preset payload when present and the user
  // has no unsaved capability edits; otherwise derive locally so the badge
  // still reports Custom honestly.
  function capabilityPresetState(ctx) {
    var X = ctx.getX();
    var cp = (X.data && X.data.capability_preset) || null;
    var fields = {};
    PRESET_KEYS.forEach(function (k) { fields[k] = capFieldValue(ctx, X, k); });
    if (cp && cp.id && !pendingCapabilityEdit(X)) {
      var lab = cp.label_key
        ? t(cp.label_key, null, cp.label || presetLabel(String(cp.id)))
        : presetLabel(String(cp.id), cp.label);
      return { id: String(cp.id), label: lab, fields: fields };
    }
    for (var i = 0; i < PRESETS.length; i++) {
      var p = PRESETS[i], match = true;
      Object.keys(p.fields).forEach(function (k) {
        if (fields[k] !== p.fields[k]) match = false;
      });
      if (match) return { id: p.id, label: presetLabel(p.id), fields: fields };
    }
    return { id: 'custom', label: presetLabel('custom'), fields: fields };
  }
  function badgeTitle(fields) {
    var marks = { allow_write: 'write', allow_shell: 'shell', allow_browser: 'browser',
      allow_screenshots: 'shots', allow_subagents: 'subagents' };
    return t('settings.preset.badge_title', {
      write: fields.allow_write ? '\u2713' : '\u2717',
      shell: fields.allow_shell ? '\u2713' : '\u2717',
      browser: fields.allow_browser ? '\u2713' : '\u2717',
      shots: fields.allow_screenshots ? '\u2713' : '\u2717',
      subagents: fields.allow_subagents ? '\u2713' : '\u2717',
    }, 'Capability flags: write {write} \u00b7 shell {shell} \u00b7 browser {browser} \u00b7 screenshots {shots} \u00b7 subagents {subagents}');
  }
  // One click applies a preset through the CAS-protected settings API. Any
  // unsaved structured edits are committed first so the preset write never
  // silently discards them (save() clears X.pending on success).
  function applyPreset(ctx, id) {
    var X = ctx.getX();
    if (!X || X.presetBusy) return;
    var run = function () {
      X.presetBusy = id;
      if (ctx.render) ctx.render();
      ctx.save({ file: 'user', preset: id }, '/api/settings/preset',
        t('settings.preset.applied', { name: presetLabel(id) },
          'Capability preset applied: ' + presetLabel(id)))
        .then(function (j) {
          if (!X) return j;
          X.presetBusy = '';
          if (ctx.render) ctx.render();
          return j;
        });
    };
    var pend = X.pending ? Object.keys(X.pending).filter(function (k) {
      return X.pending[k] !== undefined;
    }) : [];
    if (pend.length) {
      ctx.commit(null).then(function (j) { if (j && j.ok) run(); });
      return;
    }
    run();
  }

  // ----- Models & Rates: the profile rows shared by Essential and discovery ---
  function profileListSection(ctx, f) {
    var X = ctx.getX();
    var org = ctx.fileProfileOrganization(f);
    var names = [].concat(org.groups.local, org.groups.hosted, org.groups.image);
    var box = h('div', {});
    if (!names.length) {
      box.appendChild(h('div', { class: 'tip',
        text: t('settings.essential.no_profiles', null, 'No profiles yet. Scan a local server above, add a hosted provider below, or create one manually \u2014 then import the models you want to use.') }));
    } else {
      var defName = (f.settings || {}).default_profile || '';
      var calMap = (X.data && X.data.calibration) || {};
      names.forEach(function (n) {
        var p = f.profiles[n] || {};
        // WP-91102B: an unedited starter-template profile (model still the
        // REPLACE_WITH_MODEL_ID placeholder) is not a usable profile — render
        // a labelled, non-actionable guard row instead of a normal row.
        if (isPlaceholderProfile(p)) {
          box.appendChild(placeholderProfileRow(n));
          return;
        }
        var sub = (p.model || '(no model set)') + (p.base_url ? ' @ ' + p.base_url : '');
        var cal = calMap[n] || {};
        var hosted = !!cal.is_hosted;
        var rescanHosted = hosted || String(p.tier || '').toLowerCase() === 'hosted';
        var isImg = !!cal.is_image_model;
        var calibrating = profileCalibrating(n);
        var evInfo = benchmarkEvidenceInfo(benchmarkEvidenceForProfile(n, cal, p, X.data), t);
        var row = h('div', { class: 'prow' },
          h('div', { class: 'prow-main' },
            h('div', { class: 'prow-head' },
              h('b', { class: 'prow-name ellip', text: n, title: 'open this profile', style: 'cursor:pointer',
                onclick: function () { ctx.gotoProfile(n); } }),
              n === X.data.active_profile ? h('span', { class: 'tag act', text: 'active' }) : null,
              n === defName ? h('span', { class: 'tag', text: 'default' }) : null,
              isImg ? h('span', { class: 'tag image', text: '\uD83C\uDFA8 image' }) : null,
              hosted ? h('span', { class: 'tag hosted', text: '\u2601 hosted' }) : null,
              ctx.ratePill(n)),
            h('div', { class: 'prow-sub mono ellip', text: sub, title: sub }),
            h('div', { class: 'prow-chips' }, calChips(cal), benchmarkEvidenceChip(evInfo, h)),
            evInfo ? h('div', { class: 'muted small-text', style: 'margin-top:2px;overflow-wrap:anywhere', text: benchmarkEvidenceLine(evInfo), title: evInfo.title }) : null,
            h('div', { class: 'prow-cal small-text ' + (hosted ? 'muted' : currentCalibration(cal) ? 'ok' : cal.calibrated ? 'stale' : 'muted'), style: 'white-space:pre-wrap;overflow-wrap:anywhere',
              text: calLine(cal), title: calTitle(cal) })),
          h('span', { class: 'prow-actions' },
            h('button', {
              class: 'small',
              text: calibrating ? t('settings.profile.calibrating', null, 'Calibrating\u2026')
                : (isImg ? t('settings.profile.probe_image', null, 'Probe image') : t('settings.profile.calibrate', null, 'Calibrate')),
              disabled: hosted || calibrating,
              title: hosted ? t('gui.menu.calibrate_hosted_disabled', null, 'Calibration disabled for hosted models')
                : (isImg ? t('settings.profile.probe_image_title', null, 'Run a fast 1-call image check to verify endpoint readiness and latency')
                  : t('settings.profile.calibrate_title', null, 'Measure this model and store the scores in its model card')),
              onclick: function () { ctx.calibrate(n, 'quick'); },
            }),
            calibrating ? h('span', { class: 'muted small-text', text: t('settings.profile.calibrating', null, 'Calibrating\u2026') }) : null,
            n === defName ? h('button', { class: 'small ghost', disabled: true, text: t('settings.profile.default', null, 'Default') })
              : h('button', { class: 'small', text: t('settings.profile.set_default', null, 'Set default'), onclick: function () { ctx.setDefaultProfile(n); } }),
            rescanHosted ? hostedRescanButton(n, ctx.hcRender) : null,
            h('button', { class: 'small', text: t('gui.rename', null, 'Rename'), title: t('settings.profile.rename_title', null, 'Rename this profile (the default-profile and role references follow it)'), onclick: function () { ctx.renameProfileNamed(n); } }),
            h('button', { class: 'small danger', text: t('gui.delete', null, 'Delete'), onclick: function () { ctx.delProfileNamed(n); } })));
        box.appendChild(row);
      });
    }
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' },
      h('button', { class: 'small', text: t('settings.profile.new', null, '+ New profile'), onclick: function () { ctx.newProfile(); } }),
      h('button', { class: 'small', text: t('settings.profile.add_hosted', null, '+ Add Hosted Provider\u2026'), onclick: function () { openHostedDialog(ctx.hcRender); },
        title: t('settings.profile.add_hosted_title', null, 'Connect a hosted API key, verify it live, and import its models as profiles') }),
      h('button', { class: 'small', text: t('gui.menu.calibrate_all', null, 'Calibrate Multiple\u2026'), onclick: function () { ctx.calibrateAll(); },
        title: t('settings.profile.calibrate_all_title', null, 'Choose local profiles to calibrate (hosted models are skipped)') }),
      h('span', { class: 'muted small-text grow', text: t('settings.profile.calibrate_hint', null, 'Calibrating takes about a minute and streams to the Output tab.') })));
    return box;
  }

  function modelsRatesBody(ctx) {
    var f = ctx.file();
    var box = h('div', {});
    box.appendChild(ctx.scanner());
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin:14px 0 6px',
      text: t('settings.essential.profiles_hint', { where: XWhichLabel(ctx) },
        'Profiles in ' + XWhichLabel(ctx) + ' \u2014 calibrate the ones you actually use:') }));
    box.appendChild(profileListSection(ctx, f));
    return box;
  }
  function XWhichLabel(ctx) {
    return ctx.getX().which === 'user'
      ? t('settings.essential.user_config', null, 'the user config')
      : t('settings.essential.project_config', null, 'this project');
  }

  // ----- Capability Preset -----------------------------------------------------
  function presetBody(ctx) {
    var X = ctx.getX();
    var st = capabilityPresetState(ctx);
    var wrap = h('div', { class: 'ess-preset' });
    wrap.appendChild(h('div', { class: 'row ess-preset-state', style: 'gap:8px;flex-wrap:wrap;margin-bottom:8px' },
      h('span', { class: 'muted small-text', text: t('settings.preset.current', null, 'Current:') }),
      h('span', { id: 'settingsPresetBadge', class: 'tag ess-preset-badge' + (st.id === 'custom' ? ' warn' : ' act'),
        'data-preset-state': st.id, text: st.label, title: badgeTitle(st.fields) })));
    var grid = h('div', { class: 'ess-preset-grid' });
    PRESETS.forEach(function (p) {
      var active = st.id === p.id;
      grid.appendChild(h('button', {
        type: 'button', 'data-preset': p.id, 'data-testid': 'preset-' + p.id,
        class: 'ess-preset-card' + (active ? ' on' : ''),
        disabled: !!X.presetBusy,
        'aria-pressed': active ? 'true' : 'false',
        title: badgeTitle(st.fields),
        onclick: function () { applyPreset(ctx, p.id); },
      },
        h('b', { text: presetLabel(p.id) }),
        h('div', { class: 'small-text ess-preset-desc', text: presetDesc(p.id) }),
        active ? h('span', { class: 'tag act ess-preset-on', text: t('settings.preset.active_tag', null, 'active') }) : null));
    });
    wrap.appendChild(grid);
    if (st.id === 'custom') {
      wrap.appendChild(h('div', { id: 'settingsPresetCustomNote', class: 'note-box small-text', style: 'margin-top:8px',
        text: t('settings.preset.custom_hint', null, 'Custom: your capability flags do not match a preset. Fine-tune allow_write, allow_shell, allow_browser, allow_screenshots and allow_subagents in Show Advanced Settings \u2192 All settings; nothing you set there is overwritten.') }));
    }
    wrap.appendChild(h('div', { class: 'muted small-text ess-preset-hint', style: 'margin-top:8px',
      text: t('settings.preset.hint', null, 'Selecting a preset writes allow_write, allow_shell, allow_browser, allow_screenshots and allow_subagents in one conflict-safe saved change. Editing any of them by hand switches this badge to Custom.') }));
    if (X.presetBusy) {
      wrap.appendChild(h('div', { id: 'settingsPresetSaving', class: 'tip', text: t('settings.preset.saving', null, 'Applying preset\u2026') }));
    }
    return wrap;
  }

  // ----- Spend Limit ------------------------------------------------------------
  function spendRow(ctx, key, label, helpText) {
    var X = ctx.getX();
    var item = ctx.schemaItem(key);
    if (!item) return null;
    var pend = X.pending ? X.pending[key] : undefined;
    var cur = pend !== undefined && pend !== null ? pend : ctx.universalValue(item);
    var input = h('input', {
      type: 'number', min: '0', step: 'any', class: 'ess-spend-input',
      value: (cur === undefined || cur === null) ? '' : String(cur),
      'aria-label': label, 'data-setting-key': key, autocomplete: 'off', spellcheck: false,
    });
    input.addEventListener('change', function () {
      var raw = input.value.trim();
      var v = raw === '' ? null : (item.type === 'int' ? parseInt(raw, 10) : parseFloat(raw));
      if (raw !== '' && isNaN(v)) { PDC.toast(t('settings.spend.invalid', null, 'Enter a USD amount (0 means no limit).'), true); return; }
      var payload = { file: X.which, profile: null };
      if (v === null) { payload.removes = [key]; payload.changes = {}; }
      else { payload.changes = {}; payload.changes[key] = v; payload.removes = []; }
      ctx.save(payload, '/api/settings/set');
    });
    var row = h('div', { class: 'ess-spend-row' },
      h('label', { class: 'ess-spend-label' },
        h('b', { text: label }), ' ',
        h('div', { class: 'help', text: helpText })),
      input);
    return row;
  }
  function spendLimitBody(ctx) {
    var X = ctx.getX();
    var box = h('div', {});
    box.appendChild(h('div', { class: 'help ess-help',
      text: t('settings.spend.help', null, 'Caps stop the agent before the next billable model call once estimated spend reaches the limit. 0 or empty means no limit.') }));
    box.appendChild(spendRow(ctx, 'max_cost',
      t('settings.spend.session', null, 'Session / run cap (USD)'),
      t('settings.spend.session_help', null, 'max_cost: one ceiling for the current run or session \u2014 the agent stops before the next call once estimated spend reaches it. It resets with each new run, it is not a monthly bill.')));
    var strictItem = ctx.schemaItem('strict_cost_budget');
    if (strictItem) {
      var pendStrict = X.pending ? X.pending.strict_cost_budget : undefined;
      var strictVal = pendStrict !== undefined && pendStrict !== null ? pendStrict : ctx.universalValue(strictItem);
      var strictChk = h('input', { type: 'checkbox', checked: !!strictVal, 'data-setting-key': 'strict_cost_budget' });
      strictChk.addEventListener('change', function () {
        ctx.save({ file: X.which, profile: null, changes: { strict_cost_budget: !!strictChk.checked }, removes: [] },
          '/api/settings/set');
      });
      box.appendChild(h('label', { class: 'chk ess-strict-row' }, strictChk, ' ',
        h('span', {}, h('b', { text: t('settings.spend.strict', null, 'Strict reservation cap') }),
          h('div', { class: 'help', text: t('settings.spend.strict_help', null, 'strict_cost_budget: reserve a conservative maximum before every billable call and refuse unknown pricing or unbounded output, instead of estimating after the fact.') }))));
    }
    if (ctx.schemaItem('daily_max_cost')) {
      box.appendChild(spendRow(ctx, 'daily_max_cost',
        t('settings.spend.daily', null, 'Daily cap (USD)'),
        t('settings.spend.daily_help', null, 'daily_max_cost: stops once the calendar-day total across runs reaches this amount; the counter resets at midnight UTC.')));
    } else {
      box.appendChild(h('div', { class: 'muted small-text', style: 'margin-top:6px',
        text: t('settings.spend.daily_unavailable', null, 'Daily cap: not available in this build yet \u2014 the session / run cap above is the active limit.') }));
    }
    return box;
  }

  // ----- Language & Theme ---------------------------------------------------------
  function langThemeWidgets(ctx) {
    var X = ctx.getX(), d = X.data || {};
    var LANG_NAMES = {
      en: 'English (en)', es: 'Espa\u00f1ol (es)', fr: 'Fran\u00e7ais (fr)',
      de: 'Deutsch (de)', 'pt-br': 'Portugu\u00eas (BR) (pt-br)',
      ja: '\u65e5\u672c\u8a9e (ja)', zh: '\u4e2d\u6587 (zh)'
    };
    var langCodes = (PDC.supportedLangs && PDC.supportedLangs.length)
      ? PDC.supportedLangs : (ctx.defaultLangs || ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh']);
    var langSel = h('select', { class: 'small', title: t('settings.language_hint', null, 'Choose the language for menus and messages.') },
      langCodes.map(function (code) { return h('option', { value: code, text: LANG_NAMES[code] || code }); }));
    langSel.value = langCodes.indexOf(PDC.lang) >= 0 ? PDC.lang : 'en';
    langSel.addEventListener('change', function () {
      if (!PDC.setLang) return;
      ctx.trackRevisionWrite(PDC.setLang(langSel.value, true));
    });
    var replyVal = (d.resolved && d.resolved.llm_reply_language && d.resolved.llm_reply_language.value) || 'match_ui';
    var replySel = h('select', { class: 'small', title: t('settings.llm_reply_language_hint', null, 'Language the model writes its prose explanations in.') },
      h('option', { value: 'match_ui', text: t('settings.reply_lang.match_ui', null, 'Match UI (match_ui)') }),
      h('option', { value: 'auto', text: t('settings.reply_lang.auto', null, 'Auto (auto)') }),
      h('option', { value: 'en', text: 'English (en)' }),
      h('option', { value: 'es', text: 'Espa\u00f1ol (es)' }));
    replySel.value = replyVal;
    replySel.addEventListener('change', function () {
      ctx.save({ file: 'user', profile: null, changes: { llm_reply_language: replySel.value }, removes: [] }, '/api/settings/set');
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
    if (personaVal && !knownPackIds[personaVal]) personaOpts.push(h('option', { value: personaVal, text: personaVal }));
    var personaSel = h('select', {
      class: 'small', 'data-setting': 'persona_pack',
      title: t('settings.persona_pack_hint', null, 'Stylistic Persona Pack: frames UI action labels, TUI cues, briefings, debriefs, and a concise prompt tone without weakening safety or permissions.'),
    }, personaOpts);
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
      ctx.save({ file: 'user', profile: null, changes: { persona_pack: val, picard_mode: val === 'the_captain' }, removes: [] }, '/api/settings/set', msg);
    });
    var hcVal = !!((d.resolved && d.resolved.gui_high_contrast && d.resolved.gui_high_contrast.value) || (PDC.S && PDC.S.status && PDC.S.status.gui_high_contrast));
    var hcChk = h('input', {
      type: 'checkbox', checked: hcVal,
      onchange: function (e) {
        var on = !!e.target.checked;
        if (!PDC.setHighContrast) return;
        ctx.trackRevisionWrite(PDC.setHighContrast(on)).then(function (j) {
          if (!j || !j.ok) { hcChk.checked = !on; if (PDC.toast) PDC.toast(t('settings.high_contrast_failed', null, 'Could not change high contrast.'), true); return; }
          if (PDC.toast) PDC.toast(on ? t('settings.high_contrast_on', null, 'High contrast on: WCAG AAA for every theme.') : t('settings.high_contrast_off', null, 'High contrast off.'));
        });
      },
    });
    return { langSel: langSel, replySel: replySel, personaSel: personaSel, hcChk: hcChk };
  }
  function langThemeBody(ctx) {
    var w = langThemeWidgets(ctx);
    var themeName = (PDC.S && PDC.S.status && PDC.S.status.gui_theme) || '';
    var themeBtn = h('button', {
      id: 'essentialThemeBtn', type: 'button', class: 'small',
      text: t('settings.theme.manage', null, 'Theme Manager\u2026'),
      title: t('settings.theme.manage_title', null, 'Pick a theme, import or fine-tune one'),
      onclick: function () { if (PDC.openThemes) PDC.openThemes(); },
    });
    var box = h('div', { class: 'ess-lang-theme' });
    box.appendChild(h('div', { class: 'form' },
      h('label', { text: t('settings.language', null, 'Interface language') }), w.langSel,
      h('label', { text: t('settings.llm_reply_language', null, 'Model reply language') }), w.replySel,
      h('label', { text: t('settings.persona_pack', null, 'Persona') }), w.personaSel,
      h('label', { text: t('settings.theme', null, 'Theme') }),
      h('div', { class: 'row', style: 'gap:8px;flex-wrap:wrap' }, themeBtn,
        h('span', { class: 'muted small-text', text: themeName ? t('settings.theme.current', { name: themeName }, 'Theme: ' + themeName) : '' })),
      h('label', { text: t('settings.high_contrast', null, 'High contrast (WCAG AAA)') }),
      h('label', { class: 'chk', title: t('settings.high_contrast_hint', null, 'WCAG AAA contrast for any theme: text 7:1, borders 3:1, crisp focus rings. Also applies in the TUI.') },
        w.hcChk, ' ', t('settings.high_contrast_toggle', null, 'On'))));
    return box;
  }

  function essSection(id, title, subtitle) {
    var body = h('div', { class: 'ess-body' });
    var card = h('section', { id: id, class: 'ess-card', 'data-testid': id },
      h('div', { class: 'ess-head' },
        h('b', { class: 'ess-title', text: title }),
        subtitle ? h('div', { class: 'muted small-text ess-sub', text: subtitle }) : null),
      body);
    return { card: card, body: body };
  }

  function essentialTab(ctx) {
    var box = h('div', { id: 'settingsEssential', class: 'ess-wrap' });
    var s1 = essSection('essentialModelsRates',
      t('settings.essential.models_rates', null, 'Models & Rates'),
      t('settings.essential.models_rates_sub', null, 'Scan local servers, connect a hosted provider, and check each profile\u2019s measured quality and $/Mtok rates.'));
    s1.body.appendChild(modelsRatesBody(ctx));
    box.appendChild(s1.card);
    var s2 = essSection('essentialCapabilityPreset',
      t('settings.essential.capability_preset', null, 'Capability Preset'),
      t('settings.essential.capability_preset_sub', null, 'One click sets what the agent may do: write files, run shell commands, browse the web.'));
    s2.body.appendChild(presetBody(ctx));
    box.appendChild(s2.card);
    var s3 = essSection('essentialSpendLimit',
      t('settings.essential.spend', null, 'Spend Limit'),
      t('settings.essential.spend_sub', null, 'Cap what hosted models can cost before the next call happens.'));
    s3.body.appendChild(spendLimitBody(ctx));
    box.appendChild(s3.card);
    var s4 = essSection('essentialLanguageTheme',
      t('settings.essential.lang_theme', null, 'Language & Theme'),
      t('settings.essential.lang_theme_sub', null, 'Interface language, the language the model replies in, persona, theme and contrast.'));
    s4.body.appendChild(langThemeBody(ctx));
    box.appendChild(s4.card);
    return box;
  }

  export { essentialTab, profileListSection, langThemeWidgets,
    capabilityPresetState, applyPreset, PRESET_KEYS };
