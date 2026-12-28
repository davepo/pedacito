// Settings: edit profiles and every setting in the user or project config
// file. The server patches the TOML text in place (comments survive), checks
// it with the loader's own rules, and keeps the old file as <name>.bak.
import {
  HC, SCAN, currentCalibration, modelError, modelField,
  autotuneTab as renderAutotuneTab, buildHcRender, calChips, calLine, calTitle,
  calibrateAllModal, calibrateModal, checkUpdateNow, checkedAtText,
  credentialsTab as renderCredentialsTab, depsSection as renderDepsSection,
  doImport, doScan, executionModeControl, fmtCtx, fmtPricePair, fmtSize,
  groupRows, hcPicked, hcVisible, thinkingLabel, loadUpdateState, normUrl, modelFitBadge, modelFitBadgeText, scanSizeCell,
  scanFitTitle, openHostedDialog, openHostedRescan, pickedRows,
  profileCalibrating, routerCard, rowKey, sanitizeName, setPicks,
  wizard as renderWizard, importKeepDefaultControl, hostedRescanButton,
  hcImportBody, hostedPriceCell, hcImportList, hcImportStamp, PRICE_KEYS, ratePillCtx, pricingRatesSection,
  catalogSection,
} from './views/settings_providers.js';
import { MCP, loadMcp, openMcpEditor, renderMcpServers, resetMcp } from './views/settings_mcp.js';
import { policyPanel, resetPolicy } from './views/settings_policy.js';
import { benchmarkEvidenceForProfile, benchmarkEvidenceInfo, benchmarkEvidenceChip, benchmarkEvidenceLine } from './views/settings_bench_cost.js';
(function () {
  'use strict';
  var PDC = window.PDC, h = PDC.h;
  var t = function (key, vars, fb) {
    return (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
  };
  var picardText = function (label) { return PDC.picardText ? PDC.picardText(label) : label; };
  var picardTitle = function (label, baseTitle) { return PDC.picardTitle ? PDC.picardTitle(label, baseTitle) : (baseTitle || ''); };
  var COMMON = ['base_url', 'api_key', 'model', 'tier', 'vram_gb', 'json_mode', 'timeout',
    'allow_write', 'allow_shell', 'allow_browser', 'allow_screenshots', 'semantic_search', 'review',
    'scout_profile', 'specialties', 'enforce_json_schema', 'language', 'llm_reply_language'];
  var REASONING = ['thinking_level', 'max_thinking_level',
    'allow_orchestrator_thinking_override', 'disable_thinking',
    'thinking_suffix', 'step_reasoning_first',
    'incremental_edit_loop', 'edit_plan_brief', 'dynamic_tool_pruning',
    'prompt_pack', 'answer_mode', 'edit_style', 'tool_mode', 'best_of',
    'execution_mode', 'fuzzy_match', 'temperature', 'temperature_answer',
    'max_output_tokens', 'context_tokens'];
  function profileThinkingSpec() {
    if (!X || X.tab !== 'profiles' || !X.profile) return null;
    return ((X.data && X.data.thinking_specs) || {})[X.profile] || null;
  }
  var X = null;      // {data, which, tab, profile, target, pending, modal, body, revisions, conflict}
  var CAS_URLS = {
    '/api/settings/set': 1,
    '/api/settings/profile': 1,
    '/api/profiles/rename': 1,
    '/api/settings/profiles/order': 1,
  };
  function rememberRevisions(d) {
    if (!X || !d) return;
    if (!X.revisions) X.revisions = {};
    ['user', 'project'].forEach(function (k) {
      var f = d[k];
      if (f && typeof f.revision === 'string') X.revisions[k] = f.revision;
    });
  }
  PDC.syncSettingsRevision = function (which, rev) {
    if (X && rev) {
      if (!X.revisions) X.revisions = {};
      X.revisions[which || 'user'] = rev;
    }
  };
  function setSettingsData(d) {
    if (!X) return;
    if (X.data && ['user', 'project'].some(function (k) {
      return X.data[k]?.revision !== d[k]?.revision || X.data[k]?.path !== d[k]?.path;
    })) resetMcp();
    X.data = d;
    rememberRevisions(d);
  }
  function fileRevision(which) {
    if (!X) return '';
    var k = which || X.which || 'user';
    if (X.revisions && typeof X.revisions[k] === 'string' && X.revisions[k]) return X.revisions[k];
    var f = X.data && X.data[k];
    return (f && typeof f.revision === 'string') ? f.revision : '';
  }
  function withExpectedRevision(payload, url) {
    if (!CAS_URLS[url] || !payload || typeof payload !== 'object') return payload;
    var req = Object.assign({}, payload);
    var rev = fileRevision(payload.file || X.which || 'user');
    if (rev) req.expected_revision = rev;
    return req;
  }
  function ratePill(name, extraClass) { return ratePillCtx({ data: X.data, profilesOf: file }, name, extraClass); }
  // Dual-GPU Scout + Architect pairing form state (Profiles tab).
  var PAIR = { open: false, architect: '', scout: '', starter: false,
               newName: 'scout', base: 'http://localhost:11434/v1',
               model: 'qwen3:4b', vram: '8', tier: 'small', busy: false,
               msg: '' };
  var UPD = { data: null, loaded: false, busy: false, err: '' };
  var DEPS = { data: null, loaded: false, busy: false, err: '', installing: '' };
  // WP-9806B: signed out-of-band model catalog panel state (Updates tab).
  var CAT = { data: null, loaded: false, busy: '', err: '', note: '',
              diff: null, pinRev: '', bundleText: '', bundleName: '',
              pickMode: 'import' };
  var liveCalFingerprint = null, liveCalJob = '', liveSettingsBusy = false,
      liveSettingsAgain = false;
  var SETTINGS_LOAD_TIMEOUT_MS = 15000;
  var settingsLoadSeq = 0;
  var settingsLoadAbort = null;
  function closeExistingSettingsModal() {
    if (X && X.modal && typeof X.modal.close === 'function') {
      try { X.modal.close(); } catch (e) {}
    }
    var stale = document.querySelectorAll('.settings-modal');
    for (var i = 0; i < stale.length; i++) {
      var ov = stale[i].parentNode;
      if (ov && ov.classList && ov.classList.contains('overlay')) ov.remove();
      else if (stale[i].remove) stale[i].remove();
    }
  }
  function fetchSettingsPayload() {
    var ms = (typeof window !== 'undefined' && window.PDC_SETTINGS_LOAD_TIMEOUT_MS)
      || SETTINGS_LOAD_TIMEOUT_MS;
    var ctl = null;
    try { if (typeof AbortController !== 'undefined') ctl = new AbortController(); } catch (e) {}
    if (settingsLoadAbort) {
      try { settingsLoadAbort.abort(); } catch (e) {}
    }
    settingsLoadAbort = ctl;
    var timedOut = false;
    var headers = {};
    if (PDC.remote && PDC.remote.token) {
      headers['Authorization'] = 'Bearer ' + PDC.remote.token;
      if (PDC.remote.csrf) headers['X-Pedacito-CSRF'] = PDC.remote.csrf;
    }
    var opts = { method: 'GET', headers: headers };
    if (ctl) opts.signal = ctl.signal;
    var timer = setTimeout(function () {
      timedOut = true;
      if (ctl) { try { ctl.abort(); } catch (e) {} }
    }, ms);
    return fetch('/api/settings', opts).then(function (r) {
      return r.json().then(function (j) {
        if (!j || typeof j !== 'object') j = { ok: false, detail: 'invalid settings response' };
        j._status = r.status;
        return j;
      }, function () {
        return { ok: false, detail: 'invalid settings response', _status: r.status };
      });
    }, function (err) {
      if (timedOut) throw new Error(t('settings.load_timeout', null, 'The settings request timed out.'));
      throw err;
    }).finally(function () {
      clearTimeout(timer);
      if (settingsLoadAbort === ctl) settingsLoadAbort = null;
    });
  }
  function showSettingsLoadError(instance, detail) {
    if (!instance || X !== instance || !instance.body) return;
    var msg = detail || t('settings.load_failed', null, 'Could not load settings.');
    var retry = h('button', {
      id: 'settingsRetryBtn', type: 'button', class: 'small',
      text: t('common.retry', null, 'Retry'),
      onclick: function () { loadSettings(instance); },
    });
    var box = h('div', { id: 'settingsLoadError', class: 'note-box err', role: 'alert' },
      h('div', { text: msg }),
      h('div', { class: 'row', style: 'margin-top:8px' }, retry));
    PDC.clear(instance.body).appendChild(box);
  }
  function loadSettings(instance) {
    if (!instance || X !== instance || !instance.body) return;
    var seq = ++settingsLoadSeq;
    PDC.clear(instance.body).appendChild(h('div', { class: 'tip', text: t('common.loading', null, 'Loading\u2026') }));
    fetchSettingsPayload().then(function (d) {
      if (seq !== settingsLoadSeq || X !== instance || !document.body.contains(instance.body)) return;
      if (!d || d.ok === false || !Array.isArray(d.schema)) {
        var detail = (d && (d.detail || d.error)) || t('settings.load_failed', null, 'Could not load settings.');
        showSettingsLoadError(instance, detail);
        return;
      }
      setSettingsData(d);
      pickDefaults();
      render();
    }).catch(function (err) {
      if (seq !== settingsLoadSeq || X !== instance || !document.body.contains(instance.body)) return;
      var detail = (err && err.message) || t('settings.load_failed', null, 'Could not load settings.');
      showSettingsLoadError(instance, detail);
    });
  }
  PDC.openSettings = function (opts) {
    opts = opts || {};
    closeExistingSettingsModal();
    resetMcp(); resetPolicy();
    if (settingsLoadAbort) {
      try { settingsLoadAbort.abort(); } catch (e) {}
      settingsLoadAbort = null;
    }
    settingsLoadSeq++;
    X = { data: null, which: opts.which || 'user',
          tab: opts.tab || 'discovery', profile: opts.profile || '',
          target: opts.target || '', pending: {},
          rawDraft: {}, rawConflict: null, revisions: {}, conflict: null,
          search: opts.search || '', focusSearch: !!opts.search };
    liveCalFingerprint = null;
    liveCalJob = '';
    UPD = { data: null, loaded: false, busy: false, err: '' };
    DEPS = { data: null, loaded: false, busy: false, err: '', installing: '' };
    CAT = { data: null, loaded: false, busy: '', err: '', note: '',
            diff: null, pinRev: '', bundleText: '', bundleName: '',
            pickMode: 'import' };
    X.modal = PDC.modal(t('gui.settings', null, 'Settings'), h('div', { class: 'tip', text: t('common.loading', null, 'Loading\u2026') }), [{ label: t('common.close', null, 'Close') }], { wide: true });
    if (X.modal && X.modal.box) X.modal.box.classList.add('settings-modal');
    X.body = X.modal.body;
    loadSettings(X);
  };
  function hasDirtyEdits() {
    if (!X) return false;
    if (X.pending && Object.keys(X.pending).length > 0) return true;
    if (X.rawConflict || X.conflict) return true;
    if (X.rawDraft) {
      var dk = Object.keys(X.rawDraft);
      for (var i = 0; i < dk.length; i++) {
        if (X.rawDraft[dk[i]] !== null && X.rawDraft[dk[i]] !== undefined) return true;
      }
    }
    var rawEl = X.body && X.body.querySelector('#rawText');
    if (rawEl) {
      var f = file();
      if (rawEl.value !== ((f && f.text) || '')) return true;
    }
    return false;
  }
  PDC.rerenderSettings = function () {
    if (!X || !X.data || !X.body || !document.body.contains(X.body)) return;
    if (hasDirtyEdits()) return;
    if (X.modal && X.modal.box) {
      var titleEl = X.modal.box.querySelector('.modal-head h3, .modal-head b, header h3');
      if (titleEl) titleEl.textContent = t('gui.settings', null, 'Settings');
    }
    render();
  };
  PDC.syncSettingsFromState = function (status) {
    if (!X || !X.data || !X.body || !document.body.contains(X.body) || !status) return;
    // `/api/state?lite=1` omits `status.calibration` and sends `calibration_hash`
    // instead. Never overwrite `X.data.calibration` with `{}` when the field is
    // absent (doing so strips `is_hosted` from every hosted profile in Settings).
    // app.js carries the previous full catalog forward on a lite poll.
    var hasCalObj = !!(!status.calibration_hash && status.calibration && typeof status.calibration === 'object'
      && Object.keys(status.calibration).length);
    var cal = hasCalObj ? status.calibration : (X.data.calibration || {});
    var fingerprint = status.calibration_hash
      ? 'h:' + String(status.calibration_hash)
      : JSON.stringify(Object.keys(cal).sort().map(function (name) {
          var item = cal[name] || {};
          return [name, item.calibrated_at || '', Number(item.card_score || 0), !!item.calibrated_stale, !!item.is_hosted, item.calibrated, item.is_image_model, item.image_ok, item.image_invalidated, item.calibration_partial, item.calibration_counts, item.score_measured, item.image_error || '', item.notes || []];
        }));
    var job = status.job && status.job.kind === 'calibrate'
      ? String(status.job.id || '') + ':' + String(status.job.title || '') : '';
    var changed = liveCalFingerprint !== null && fingerprint !== liveCalFingerprint;
    var finished = !!liveCalJob && !job;
    var jobChanged = job !== liveCalJob;
    liveCalFingerprint = fingerprint;
    liveCalJob = job;
    if (hasCalObj) X.data.calibration = cal;
    if (hasDirtyEdits()) return;
    if (changed || finished) refreshSettingsSnapshot();
    else if (jobChanged) PDC.rerenderSettings();
  };
  var refreshSettingsSeq = 0;
  function refreshSettingsSnapshot() {
    if (liveSettingsBusy) { liveSettingsAgain = true; return; }
    if (!X || !X.body || !document.body.contains(X.body) || hasDirtyEdits()) return;
    var instance = X;
    var seq = ++refreshSettingsSeq;
    liveSettingsBusy = true;
    fetchSettingsPayload().then(function (data) {
      if (seq !== refreshSettingsSeq || X !== instance || !X.body || !document.body.contains(X.body) || hasDirtyEdits()) return;
      if (!data || data.ok === false || !Array.isArray(data.schema)) return;
      setSettingsData(data);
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
  function reloadSettingsAfterConflict() {
    if (!X) return;
    var instance = X;
    X.conflict = null;
    X.pending = {};
    X.rawDraft = {};
    X.rawConflict = null;
    var seq = ++settingsLoadSeq;
    PDC.clear(instance.body).appendChild(h('div', { class: 'tip', text: t('common.loading', null, 'Loading\u2026') }));
    fetchSettingsPayload().then(function (d) {
      if (seq !== settingsLoadSeq || X !== instance || !document.body.contains(instance.body)) return;
      if (!d || d.ok === false || !Array.isArray(d.schema)) {
        showSettingsLoadError(instance, (d && (d.detail || d.error)) || t('settings.load_failed', null, 'Could not load settings.'));
        return;
      }
      setSettingsData(d);
      pickDefaults();
      render();
      PDC.toast(t('settings.conflict.reloaded', null, 'Settings reloaded from disk.'));
    }).catch(function (err) {
      if (seq !== settingsLoadSeq || X !== instance || !document.body.contains(instance.body)) return;
      showSettingsLoadError(instance, (err && err.message) || t('settings.load_failed', null, 'Could not load settings.'));
    });
  }
  function conflictBanner() {
    var c = X.conflict;
    var revNote = (c.expectedRevision || c.currentRevision)
      ? ' (' + (c.expectedRevision ? c.expectedRevision.slice(0, 8) : '?')
        + ' \u2192 ' + (c.currentRevision ? c.currentRevision.slice(0, 8) : '?') + ')'
      : '';
    return h('div', { id: 'settingsConflictBanner', class: 'note-box err', role: 'alert', style: 'margin-bottom:10px' },
      h('div', { style: 'font-weight:700;margin-bottom:4px', text: t('settings.conflict.title', null, 'Settings conflict') }),
      h('div', { id: 'settingsConflictDetail', class: 'small-text', text: c.detail + revNote }),
      h('div', { class: 'small-text', style: 'margin-top:4px', text: t('settings.conflict.hint', null, 'Another window or tab saved a newer config. Reload to get the latest values, then reapply your edit.') }),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', {
          id: 'settingsConflictReloadBtn', type: 'button', class: 'small primary',
          text: t('settings.conflict.reload', null, 'Reload'),
          onclick: reloadSettingsAfterConflict,
        })));
  }
  var revisionWaiters = [];
  function trackRevisionWrite(promise) {
    if (!promise || typeof promise.then !== 'function') {
      return Promise.resolve(null);
    }
    var tracked = promise.then(function (j) {
      if (j && j.ok && typeof j.revision === 'string' && j.revision && X) {
        if (!X.revisions) X.revisions = {};
        X.revisions.user = j.revision;
      }
      return j;
    }, function () { return null; });
    var clear = function () {
      var i = revisionWaiters.indexOf(tracked);
      if (i >= 0) revisionWaiters.splice(i, 1);
    };
    revisionWaiters.push(tracked);
    tracked.then(clear, clear);
    return tracked;
  }
  function waitForRevisionWrites() {
    if (!revisionWaiters.length) return Promise.resolve();
    return Promise.all(revisionWaiters.slice()).then(function () {}, function () {});
  }
  function save(payload, url, okMsg) {
    return waitForRevisionWrites().then(function () {
      var req = withExpectedRevision(payload, url);
      var structured = !!CAS_URLS[url];
      return PDC.api(url, req).then(function (j) {
        if (!j || !j.ok) {
          if (j && j._status === 409 && j.stale && url === '/api/settings/raw') {
            var targetWhich = (payload && payload.file) || X.which;
            if (!X.rawDraft) X.rawDraft = {};
            X.rawDraft[targetWhich] = (payload && payload.text) || '';
            X.rawConflict = {
              which: targetWhich,
              detail: j.detail || 'The config file changed since you loaded it.',
              expectedRevision: j.expected_revision || '',
              currentRevision: j.current_revision || '',
              currentText: j.current_text || '',
              submittedText: j.submitted_text || ((payload && payload.text) || ''),
              showCompare: true,
            };
            render();
            PDC.toast(X.rawConflict.detail, true);
            return j;
          }
          if (j && j._status === 409 && structured) {
            var which = (payload && payload.file) || X.which;
            X.conflict = {
              url: url,
              which: which,
              detail: j.detail || t('settings.conflict.detail', null, 'The config file changed since you loaded it. Reload before saving.'),
              expectedRevision: j.expected_revision || (req && req.expected_revision) || fileRevision(which) || '',
              currentRevision: j.current_revision || '',
            };
            render();
            PDC.toast(X.conflict.detail, true);
            return j;
          }
          PDC.toast((j && j.detail) || 'could not save', true);
          return j || { ok: false };
        }
        X.rawConflict = null;
        X.conflict = null;
        if (X.rawDraft) X.rawDraft[X.which] = null;
        setSettingsData(j); X.pending = {};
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
    }).catch(function (e) {
      var detail = (e && e.message) || 'Could not reach the GUI server.';
      PDC.toast(detail, true);
      return { ok: false, detail: detail };
    });
  }
  function orgFromProfilesMap(profMap, orgObj) {
    var calMap = (X && X.data && X.data.calibration) || {};
    var prefs = (X && X.data && X.data.profile_prefs) || {};
    var sortObj = (orgObj && orgObj.sort) || prefs.sort || { local: 'manual', hosted: 'manual', image: 'manual' };
    var gn = (orgObj && orgObj.group_names) || null;
    if (gn) return { groups: { local: (gn.local || []).slice(), hosted: (gn.hosted || []).slice(), image: (gn.image || []).slice() }, sort: Object.assign({ local: 'manual', hosted: 'manual', image: 'manual' }, sortObj) };
    var groups = { local: [], hosted: [], image: [] };
    Object.keys(profMap || {}).sort().forEach(function (n) {
      var cal = calMap[n] || {}, body = (profMap && profMap[n]) || {};
      if (cal.is_image_model || String(body.modality || '').toLowerCase() === 'image') groups.image.push(n);
      else if (cal.is_hosted) groups.hosted.push(n);
      else groups.local.push(n);
    });
    return { groups: groups, sort: Object.assign({ local: 'manual', hosted: 'manual', image: 'manual' }, sortObj) };
  }
  function fileProfileOrganization(f) { return orgFromProfilesMap((f && f.profiles) || {}, f && f.profile_organization); }
  function mergedProfileOrganization() {
    var merged = {};
    ['user', 'project'].forEach(function (k) {
      var pf = (X && X.data && X.data[k] && X.data[k].profiles) || {};
      Object.keys(pf).forEach(function (n) { merged[n] = pf[n]; });
    });
    return orgFromProfilesMap(merged, X && X.data && X.data.profile_organization);
  }
  // ----- typed controls ----------------------------------------------------------
  function control(item, value, onchange, placeholder, inheritLabel) {
    var typ = item.type, el;
    if (item.name === 'scout_profile' || item.name === 'architect_provider') {
      var org = mergedProfileOrganization();
      var localNames = org.groups.local || [];
      var hostedNames = org.groups.hosted || [];
      var allKnown = localNames.concat(hostedNames, org.groups.image || []);
      var noneLabel = item.name === 'architect_provider'
        ? 'None (single-model runs)' : 'None (use active profile)';
      el = h('select', {});
      if (inheritLabel) el.appendChild(h('option', { value: '__inherit__', text: inheritLabel }));
      el.appendChild(h('option', { value: '', text: noneLabel }));
      if (localNames.length) {
        el.appendChild(h('optgroup', { label: t('settings.profiles.group.local', null, 'Local') },
          localNames.map(function (n) { return h('option', { value: n, text: n }); })));
      }
      if (hostedNames.length) {
        el.appendChild(h('optgroup', { label: t('settings.profiles.group.hosted', null, 'Hosted') },
          hostedNames.map(function (n) { return h('option', { value: n, text: n + ' [hosted]' }); })));
      }
      if (value && allKnown.indexOf(value) < 0) el.appendChild(h('option', { value: value, text: value }));
      el.value = (value === undefined || value === null) ? (inheritLabel ? '__inherit__' : '') : String(value);
      el.addEventListener('change', function () { onchange(el.value === '__inherit__' ? null : el.value); });
      return el;
    }
    if (item.name === 'execution_mode') {
      // WP-9801: the override select lives in the profile-form module (localized labels + rationale tooltips).
      return executionModeControl(item, value, onchange, inheritLabel,
        t('gui.settings.execution_mode_hint', null, 'Execution loop for this profile: Auto picks deterministically from the measured model, context and task; a named loop is an explicit override that wins over Auto.'));
    }
    if (item.name === 'specialties') {
      var canon = (X.data && X.data.specialty_tags) || [];
      var sel = (value === undefined || value === null) ? [] : (value || []).slice();
      var wrap = h('div', { class: 'spec-tags' });
      function emit() { onchange(sel.length ? sel.slice() : null); }
      function pill(tag, label) {
        var b = h('button', { type: 'button', title: tag, class: 'spec-pill' + (sel.indexOf(tag) >= 0 ? ' on' : ''), text: label });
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
      var custom = h('input', { type: 'text', class: 'small', spellcheck: false, placeholder: 'custom tag \u2014 lowercase slug, then Enter' });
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
        out.appendChild(h('div', {
          class: 'help',
          text: det.length ? 'Card-detected: ' + det.join(', ') + ' \u2014 applies while no tags are set here.'
            : 'No tags set: the model card (or the model name) decides.',
        }));
      }
      return out;
    }
    if (item.name === 'thinking_level' && inheritLabel) {
      var tspec = profileThinkingSpec();
      if (tspec && (tspec.mode === 'none' || !(tspec.options || []).length)) {
        var naTitle = t('gui.thinking.na_title', null, 'Thinking controls are not available for this model (mode: none).');
        return h('select', { disabled: true, title: naTitle, 'aria-label': 'thinking_level' },
          [h('option', { value: '__na__', text: t('gui.thinking.na', null, 'N/A') + ' (non-thinking)' })]);
      }
      var allowed = (tspec && Array.isArray(tspec.options) && tspec.options.length)
        ? tspec.options.slice() : (item.choices || []).slice();
      var topts = [['__inherit__', inheritLabel]].concat(allowed.map(function (c) { return [c, thinkingLabel(c)]; }));
      el = h('select', { title: (tspec && tspec.ui_hint) ? tspec.ui_hint : null },
        topts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      var tunset = value === undefined || value === null;
      el.value = (tunset || allowed.indexOf(value) < 0) ? '__inherit__' : value;
      el.addEventListener('change', function () { onchange(el.value === '__inherit__' ? null : el.value); });
      return el;
    }
    if (typ === 'bool' || item.choices) {
      var opts = typ === 'bool' ? [['true', 'on'], ['false', 'off']]
        : item.choices.map(function (c) {
            var lbl = (item.name === 'thinking_level' || item.name === 'max_thinking_level')
              ? thinkingLabel(c) : (c === '' ? '(none)' : c);
            return [c, lbl];
          });
      if (inheritLabel) opts = [['__inherit__', inheritLabel]].concat(opts);
      el = h('select', {}, opts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
      var unset = value === undefined || value === null;
      el.value = unset ? (inheritLabel ? '__inherit__' : '\u0000') : (typ === 'bool' ? String(value) : value);
      el.addEventListener('change', function () {
        var v = el.value;
        if (v === '__inherit__') onchange(null);
        else if (v !== '\u0000') onchange(typ === 'bool' ? v === 'true' : v);
      });
      return el;
    }
    if (typ === 'table') return h('span', { class: 'muted small-text', text: 'edit in the Raw file tab' });
    var shown = value === undefined ? '' : (typ === 'list' ? (value || []).join(', ') : String(value));
    el = h('input', {
      type: item.secret ? 'password' : (typ === 'int' || typ === 'float' ? 'number' : 'text'), value: shown,
      placeholder: placeholder || '', step: typ === 'float' ? 'any' : null, autocomplete: 'off', spellcheck: false,
    });
    el.addEventListener('input', function () {
      var raw = el.value;
      if (raw === '' && !item.secret) { onchange(null); return; }
      if (raw === '') { onchange(undefined); return; }
      if (typ === 'int') onchange(parseInt(raw, 10));
      else if (typ === 'float') onchange(parseFloat(raw));
      else if (typ === 'list') onchange(raw.split(',').map(function (s) { return s.trim(); }).filter(Boolean));
      else onchange(raw);
    });
    return el;
  }
  function calibratedChoice(name) {
    var prof = (X.tab === 'profiles') ? X.profile : (X.tab === 'all' ? X.target : '');
    if (!prof) return null;
    var cal = ((X.data && X.data.calibration) || {})[prof];
    if (!currentCalibration(cal) || cal.is_hosted || cal.is_image_model) return null;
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
      var prof = (X.tab === 'profiles') ? X.profile : (X.tab === 'all' ? X.target : '');
      var secretSet = prof ? (((file().profiles || {})[prof] || {})._secret_set || []) : (file().settings_secret_set || []);
      return secretSet.indexOf(item.name) >= 0 ? '\u2022\u2022\u2022\u2022 set \u2014 leave blank to keep' : '';
    }
    var cal = calibratedChoice(item.name);
    if (cal) {
      var cv = Array.isArray(cal.value) ? cal.value.join(', ') : String(cal.value);
      return cv + '  (' + cal.label + ')';
    }
    var g = (file().settings || {})[item.name], r = X.data.resolved[item.name], v, tag = '';
    if (g !== undefined) { v = g; tag = '  (global)'; }
    else if (r && r.source !== 'default') { v = r.value; tag = '  (' + r.source.replace(/\s*\(.*$/, '') + ')'; }
    else { v = item.default; tag = '  (default)'; }
    if (v === '' || v == null) return 'default';
    return (Array.isArray(v) ? v.join(', ') : String(v)) + tag;
  }
  function secretSetHere(name, target) {
    if (target) return (((file().profiles || {})[target] || {})._secret_set || []).indexOf(name) >= 0;
    return (file().settings_secret_set || []).indexOf(name) >= 0;
  }
  function universalValue(item) {
    var g = (file().settings || {})[item.name];
    if (g !== undefined) return g;
    var r = X.data.resolved[item.name];
    if (r && r.value !== undefined && r.value !== null) return r.value;
    return item.default === null ? undefined : item.default;
  }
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
    if (X.conflict) body.appendChild(conflictBanner());
    var which = h('div', { class: 'row', style: 'margin-bottom:10px' },
      h('b', { text: t('settings.editing', null, 'Editing:') }),
      radio('user', t('settings.user_config', null, 'User config')),
      radio('project', t('settings.project_config', null, 'This project (.pedacito.toml)'), !d.project_open),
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
    var tabs = h('div', {
      class: 'stabs',
      role: 'tablist',
      'aria-label': t('gui.a11y.settings_tabs', null, 'Settings sections'),
      onkeydown: function (e) {
        if (PDC.handleTablistKeyDown) {
          PDC.handleTablistKeyDown(e, {
            onSelect: function (nextBtn) {
              var nextTab = nextBtn && nextBtn.getAttribute('data-stab');
              if (!nextTab) return;
              X.tab = nextTab;
              X.pending = {};
              X._refocusTab = nextTab;
              render();
            },
          });
        }
      },
    });
    [['discovery', t('settings.tab.discovery', null, 'Model discovery')],
     ['profiles', t('settings.tab.profiles', null, 'Profiles')],
     ['all', t('settings.tab.all', null, 'All settings')],
     ['autotune', t('settings.tab.autotune', null, 'Auto-Tune')],
     ['credentials', t('settings.tab.credentials', null, 'API Keys')],
     ['mcp', t('settings.tab.mcp', null, 'MCP Servers')],
     ['updates', t('settings.tab.updates', null, 'Updates')],
     ['raw', t('settings.tab.raw', null, 'Raw file / reset')]].forEach(function (tb) {
      var isOn = X.tab === tb[0];
      tabs.appendChild(h('button', {
        type: 'button',
        role: 'tab',
        'aria-selected': isOn ? 'true' : 'false',
        tabIndex: isOn ? 0 : -1,
        'data-stab': tb[0],
        class: isOn ? 'on' : '',
        text: tb[1],
        onclick: function () { X.tab = tb[0]; X.pending = {}; render(); },
      }));
    });
    body.appendChild(tabs);
    if (X._refocusTab) {
      var wantTab = X._refocusTab;
      X._refocusTab = '';
      var focusEl = tabs.querySelector('[data-stab="' + wantTab + '"]');
      if (focusEl && typeof focusEl.focus === 'function') {
        try { focusEl.focus({ preventScroll: true }); } catch (e) {}
      }
    }
    var LANG_NAMES = {
      en: 'English (en)', es: 'Espa\u00f1ol (es)', fr: 'Fran\u00e7ais (fr)',
      de: 'Deutsch (de)', 'pt-br': 'Portugu\u00eas (BR) (pt-br)',
      ja: '\u65e5\u672c\u8a9e (ja)', zh: '\u4e2d\u6587 (zh)'
    };
    var langCodes = (PDC.supportedLangs && PDC.supportedLangs.length)
      ? PDC.supportedLangs : ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh'];
    var langSel = h('select', { class: 'small', title: t('settings.language_hint', null, 'Choose the language for menus and messages.') },
      langCodes.map(function (code) { return h('option', { value: code, text: LANG_NAMES[code] || code }); }));
    langSel.value = langCodes.indexOf(PDC.lang) >= 0 ? PDC.lang : 'en';
    langSel.addEventListener('change', function () {
      if (!PDC.setLang) return;
      trackRevisionWrite(PDC.setLang(langSel.value, true));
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
      save({ file: 'user', profile: null, changes: { persona_pack: val, picard_mode: val === 'the_captain' }, removes: [] }, '/api/settings/set', msg);
    });
    var hcVal = !!((d.resolved && d.resolved.gui_high_contrast && d.resolved.gui_high_contrast.value) || (PDC.S && PDC.S.status && PDC.S.status.gui_high_contrast));
    var hcChk = h('input', {
      type: 'checkbox', checked: hcVal,
      onchange: function (e) {
        var on = !!e.target.checked;
        if (!PDC.setHighContrast) return;
        trackRevisionWrite(PDC.setHighContrast(on)).then(function (j) {
          if (!j || !j.ok) { hcChk.checked = !on; if (PDC.toast) PDC.toast(t('settings.high_contrast_failed', null, 'Could not change high contrast.'), true); return; }
          if (PDC.toast) PDC.toast(on ? t('settings.high_contrast_on', null, 'High contrast on: WCAG AAA for every theme.') : t('settings.high_contrast_off', null, 'High contrast off.'));
        });
      },
    });
    body.appendChild(h('div', { class: 'row small-text', style: 'margin:0 0 10px;gap:8px;flex-wrap:wrap' },
      h('span', { class: 'muted', text: t('settings.language', null, 'Interface language') + ':' }), langSel,
      h('span', { class: 'muted', text: t('settings.llm_reply_language', null, 'Model reply language') + ':' }), replySel,
      h('span', { class: 'muted', text: t('settings.persona_pack', null, 'Persona') + ':' }), personaSel,
      h('label', { class: 'chk', title: t('settings.high_contrast_hint', null, 'WCAG AAA contrast for any theme: text 7:1, borders 3:1, crisp focus rings. Also applies in the TUI.') },
        hcChk, ' ', t('settings.high_contrast', null, 'High contrast (WCAG AAA)')),
      h('span', { class: 'muted', style: 'margin-left:auto', text: t('settings.quick_links', null, 'Quick links:') }),
      h('button', { class: 'ghost small', text: t('gui.menu.skills', null, 'Skills library & creator\u2026'), title: t('gui.menu.skills_title', null, 'browse built-in, user and project skills; write or auto-draft custom ones'), onclick: function () { if (PDC.skillsDialog) PDC.skillsDialog(); } }),
      h('button', { id: 'policyPreviewJumpBtn', type: 'button', class: 'ghost small', 'data-setting': 'model_policy_mode', text: t('settings.policy_preview', null, 'Model policy preview'), title: t('settings.policy_preview_title', null, 'Open the six-mode model policy preview panel'), onclick: function () { if (X.tab !== 'discovery') { X.tab = 'discovery'; X.pending = {}; render(); } } })));
    if (X.tab === 'discovery') body.appendChild(discoveryTab());
    else if (X.tab === 'profiles') body.appendChild(profilesTab());
    else if (X.tab === 'all') body.appendChild(allTab());
    else if (X.tab === 'autotune') body.appendChild(autotuneTab());
    else if (X.tab === 'credentials') body.appendChild(renderCredentialsTab(render));
    else if (X.tab === 'mcp') body.appendChild(mcpTab());
    else if (X.tab === 'updates') body.appendChild(updatesTab());
    else body.appendChild(rawTab());
    body.appendChild(h('div', { class: 'muted small-text', style: 'margin-top:14px' },
      h('span', { text: 'Web: ' }),
      h('a', { href: 'https://www.pedacito.dev', target: '_blank', rel: 'noopener', style: 'color:inherit', text: 'pedacito.dev' }),
      h('span', { text: ' \u00b7 Contact: ' }),
      h('a', { href: 'mailto:contact@pedacito.dev', style: 'color:inherit', text: 'contact@pedacito.dev' })));
  }
  function radio(which, label, disabled) {
    return h('label', { class: 'chk' }, h('input', {
      type: 'radio', name: 'which', checked: X.which === which, disabled: !!disabled,
      onchange: function () { X.which = which; X.pending = {}; X.profile = ''; X.target = ''; pickDefaults(); render(); },
    }), label);
  }
  function trust() {
    var f = file();
    PDC.confirm('Trust ' + f.path + '?\n\nIt will be allowed to set: ' + f.exec_fields.join(', ') + '. These can run commands, so only trust a file you have read. Trust lapses if the file changes.', 'Trust it').then(function (ok) {
      if (ok) save({ file: 'project' }, '/api/settings/trust', 'Trusted.');
    });
  }
  function wizard() {
    return renderWizard({
      render: render,
      save: save,
      createConfigLabel: function () { return picardText('Create config'); },
      createConfigTitle: function () { return picardTitle('Create config') || null; },
      applySavedData: function (j) { setSettingsData(j); X.pending = {}; pickDefaults(); render(); },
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
    var list = hcImportList(hcPicked().map(function (m) {
      return hcImportStamp({ model: m.id, profile_name: HC.name[m.id] || m.suggested_profile_name || '', context_tokens: m.context_tokens || 0, set_default: HC.def === m.id }, m); })); if (!list) return;
    HC.importing = true; hcRenderRows();
    PDC.api('/api/providers/import', hcImportBody(list)).then(function (j) {
      HC.importing = false;
      HC.key = '';
      if (!j || !j.ok) {
        HC.err = 'Import failed: ' + ((j && j.detail) || 'bad response');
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
      if (X) { setSettingsData(j); X.pending = {}; pickDefaults(); render(); }
      PDC.toast((j.imported || []).length + ' model-named profile(s) added'
        + ((j.skipped || []).length ? ', ' + j.skipped.length + ' already there' : '')
        + (j.default_profile ? '; default is "' + j.default_profile + '"' : ''));
      PDC.refreshState();
    }).catch(function () {
      HC.err = 'Import failed: the GUI server did not answer.';
      hcRender();
      PDC.toast(HC.err, true);
    }).finally(function () {
      HC.importing = false;
      hcRenderRows();
    });
  }
  function hcRenderRows() {
    if (!HC.rows) return;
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
      var name = h('input', { type: 'text', class: 'mono', value: nm, disabled: !!m.already_imported, autocomplete: 'off', spellcheck: false });
      name.addEventListener('input', function () {
        var fixed = sanitizeName(name.value);
        if (fixed !== name.value) name.value = fixed;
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
        h('td', { class: 'small-text', text: fmtCtx(ctx), title: ctx ? PDC.fmtInt(ctx) + ' tokens' : 'context window not reported' }),
        hostedPriceCell(m, fmtPricePair(m)),
        h('td', {}, m.already_imported ? h('span', { class: 'tag', text: 'already imported' }) : null)));
    });
    box.appendChild(h('div', { class: 'hp-models' },
      h('table', { class: 'scan-table' }, h('thead', {}, head), tbody)));
    var n = hcPicked().length;
    box.appendChild(h('div', { class: 'hp-foot' },
      h('button', { class: 'primary', text: HC.importing ? 'Importing\u2026' : 'Import Selected (' + n + ')', disabled: !n || HC.importing, onclick: hcImport }),
      h('span', { class: 'muted small-text grow', text: 'one profile per model, named after the model (the radio picks the default); an existing name gets \u201c_2\u201d' })));
  }
  function hcRender() {
    return buildHcRender({
      hcRender: hcRender,
      hcRenderRows: hcRenderRows,
      hcRefreshCatalog: hcRefreshCatalog,
    });
  }
  function discoveryTab() {
    var f = file();
    var org = fileProfileOrganization(f);
    var names = [].concat(org.groups.local, org.groups.hosted, org.groups.image);
    var box = h('div', {});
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
        var rescanHosted = hosted || String(p.tier || '').toLowerCase() === 'hosted';
        var isImg = !!cal.is_image_model;
        var calibrating = profileCalibrating(n);
        var evInfo = benchmarkEvidenceInfo(benchmarkEvidenceForProfile(n, cal, p, X.data), t);
        var row = h('div', { class: 'prow' },
          h('div', { class: 'prow-main' },
            h('div', { class: 'prow-head' },
              h('b', { class: 'prow-name ellip', text: n, title: 'open this profile', style: 'cursor:pointer', onclick: function () { gotoProfile(n); } }),
              n === X.data.active_profile ? h('span', { class: 'tag act', text: 'active' }) : null,
              n === defName ? h('span', { class: 'tag', text: 'default' }) : null,
              isImg ? h('span', { class: 'tag image', text: '\uD83C\uDFA8 image' }) : null,
              hosted ? h('span', { class: 'tag hosted', text: '\u2601 hosted' }) : null, ratePill(n)),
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
              onclick: function () { calibrate(n, 'quick'); },
            }),
            calibrating ? h('span', { class: 'muted small-text', text: t('settings.profile.calibrating', null, 'Calibrating\u2026') }) : null,
            n === defName ? h('button', { class: 'small ghost', disabled: true, text: t('settings.profile.default', null, 'Default') })
              : h('button', { class: 'small', text: t('settings.profile.set_default', null, 'Set default'), onclick: function () { setDefaultProfile(n); } }),
            rescanHosted ? hostedRescanButton(n, hcRender) : null,
            h('button', { class: 'small', text: t('gui.rename', null, 'Rename'), title: t('settings.profile.rename_title', null, 'Rename this profile (the default-profile and role references follow it)'), onclick: function () { renameProfileNamed(n); } }),
            h('button', { class: 'small danger', text: t('gui.delete', null, 'Delete'), onclick: function () { delProfileNamed(n); } })));
        box.appendChild(row);
      });
    }
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' },
      h('button', { class: 'small', text: t('settings.profile.new', null, '+ New profile'), onclick: newProfile }),
      h('button', { class: 'small', text: t('settings.profile.add_hosted', null, '+ Add Hosted Provider\u2026'), onclick: function () { openHostedDialog(hcRender); },
        title: t('settings.profile.add_hosted_title', null, 'Connect a hosted API key, verify it live, and import its models as profiles') }),
      h('button', { class: 'small', text: t('gui.menu.calibrate_all', null, 'Calibrate Multiple\u2026'), onclick: calibrateAll,
        title: t('settings.profile.calibrate_all_title', null, 'Choose local profiles to calibrate (hosted models are skipped)') }),
      h('span', { class: 'muted small-text grow', text: t('settings.profile.calibrate_hint', null, 'Calibrating takes about a minute and streams to the Output tab.') })));
    box.appendChild(policyPanel({ render: render, revision: function () { return fileRevision('user'); }, applyData: function (d) { setSettingsData(d); }, syncRevision: function (rev) { if (rev) { if (!X.revisions) X.revisions = {}; X.revisions.user = rev; } } }));
    return box;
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
        h('button', { class: 'primary', text: SCAN.busy ? t('settings.scan.scanning', null, 'Scanning\u2026') : (SCAN.rows.length ? t('settings.scan.again', null, 'Scan again') : t('settings.scan.local', null, 'Scan local servers')), disabled: SCAN.busy, onclick: function () { doScan(render); } }),
        url,
        h('label', { class: 'scan-vram' }, 'VRAM (GB)', vram)),
      h('div', { class: 'muted small-text scan-hint', text: t('settings.scan.hint', null, 'probes LM Studio, Ollama, Lemonade, Strata, llama.cpp and your existing profiles') })));
    if (SCAN.err) box.appendChild(h('div', { class: 'note-box err', text: SCAN.err }));
    if (SCAN.busy) { box.appendChild(h('div', { class: 'tip', text: 'Asking each server what it has\u2026' })); return box; }
    if (!SCAN.rows.length) return box;
    var n = pickedRows().length;
    box.appendChild(h('div', { class: 'row scan-header' },
      h('span', { class: 'scan-header-title grow', text: t('settings.scan.header', { total: SCAN.rows.length, selected: n }, 'Scanned models (' + SCAN.rows.length + ') \u00b7 ' + n + ' selected') }),
      h('button', {
        id: 'scanCollapseBtn', type: 'button', class: 'small ghost',
        'aria-expanded': SCAN.collapsed ? 'false' : 'true',
        text: SCAN.collapsed ? '\u25B8 ' + t('settings.scan.show_list', null, 'Show list') : '\u25BE ' + t('settings.scan.hide_list', null, 'Hide list'),
        onclick: function () { SCAN.collapsed = !SCAN.collapsed; render(); },
      }),
      h('button', {
        id: 'scanCloseBtn', type: 'button', class: 'small ghost',
        title: t('settings.scan.close_title', null, 'Dismiss scanned models list'),
        text: '\u2715 ' + t('settings.scan.close', null, 'Close'),
        onclick: function () {
          SCAN.rows = []; SCAN.pick = {}; SCAN.name = {}; SCAN.def = ''; SCAN.err = ''; SCAN.defaultProfile = ''; SCAN.keepDefault = false;
          SCAN.collapsed = false; SCAN.collapsedGroups = {}; SCAN.apiKey = {};
          render();
        },
      })));
    if (SCAN.collapsed) return box;
    box.appendChild(h('div', { class: 'row', style: 'margin:10px 0 4px' },
      h('button', { class: 'small ghost', text: 'Select all', onclick: function () { setPicks(SCAN.rows, true, render); } }),
      h('button', { class: 'small ghost', text: 'Unselect all', onclick: function () { setPicks(SCAN.rows, false, render); } }),
      h('span', { class: 'muted small-text grow', text: 'tick only the models to import; the name box fixes version dots (\u201c3.8\u201d \u2192 \u201c3_8\u201d) as you type' })));
    var head = h('tr', {}, h('th', { text: 'import' }), h('th', { text: 'default' }), h('th', { text: 'profile name' }),
      h('th', { text: 'model' }), h('th', { text: 'ctx' }), h('th', { text: 'size' }), h('th', { text: '' }));
    var tbody = h('tbody', {});
    var last = '';
    SCAN.rows.forEach(function (r) {
      var k = rowKey(r);
      var skey = normUrl(r.server_url);
      var grpCollapsed = !!SCAN.collapsedGroups[skey];
      if (skey !== last) {
        last = skey;
        var grp = groupRows(skey);
        var needsKey = grp.some(function (x) { return !!x.requires_api_key; });
        var keyInp = null;
        if (needsKey) {
          keyInp = h('input', {
            type: 'password', class: 'scan-key mono', value: SCAN.apiKey[skey] || '',
            placeholder: t('settings.scan.api_key_placeholder', null, 'API key (or STRATA_API_KEY)'),
            autocomplete: 'off', spellcheck: false,
          });
          keyInp.addEventListener('input', function () { SCAN.apiKey[skey] = keyInp.value; });
        }
        tbody.appendChild(h('tr', { class: 'scan-server' }, h('td', { colspan: '7' },
          h('div', { class: 'sg-wrap' },
            h('div', { class: 'row sg-group' },
              h('button', {
                type: 'button', class: 'small ghost scan-fold',
                'aria-expanded': grpCollapsed ? 'false' : 'true',
                title: t('settings.scan.toggle_group', null, "Expand or collapse this server's models"),
                text: grpCollapsed ? '\u25B8' : '\u25BE',
                onclick: function () { SCAN.collapsedGroups[skey] = !SCAN.collapsedGroups[skey]; render(); },
              }),
              h('span', { class: 'grow mono small-text ellip', text: (r.provider || 'server') + '  \u00b7  ' + r.server_url + (grpCollapsed ? '  (' + grp.length + ')' : '') }),
              h('button', { class: 'small ghost', text: 'select all', onclick: function () { setPicks(grp, true, render); } }),
              h('button', { class: 'small ghost', text: 'unselect', onclick: function () { setPicks(grp, false, render); } })),
            needsKey ? h('div', { class: 'row sg-auth' },
              h('span', { class: 'tag warn', text: t('settings.scan.api_key_required', null, 'API key required') }),
              keyInp,
              h('span', { class: 'muted small-text', text: t('settings.scan.api_key_hint', null, 'The STRATA_API_KEY environment variable also works.') })) : null))));
      }
      if (grpCollapsed) return;
      var name = h('input', { type: 'text', class: 'mono', value: SCAN.name[k] === undefined ? r.suggested_profile_name : SCAN.name[k], disabled: r.already_imported });
      name.addEventListener('input', function () {
        var fixed = sanitizeName(name.value);
        if (fixed !== name.value) name.value = fixed;
        SCAN.name[k] = name.value;
      });
      var cb = h('input', { type: 'checkbox', checked: !!SCAN.pick[k], disabled: !!r.already_imported,
        onchange: function (e) { SCAN.pick[k] = e.target.checked; if (!e.target.checked && SCAN.def === k) SCAN.def = ''; render(); } });
      var rd = h('input', { type: 'radio', name: 'importdefault', checked: SCAN.def === k, disabled: !!r.already_imported,
        onchange: function () { SCAN.def = k; if (!SCAN.pick[k]) { SCAN.pick[k] = true; } render(); } });
      var fitBadge = modelFitBadge(r), fitTag = fitBadge ? h('span', { class: 'tag fit-' + fitBadge.cls,
        title: t('settings.scan.fit_title', null, scanFitTitle()), text: modelFitBadgeText(fitBadge) }) : null;
      tbody.appendChild(h('tr', { class: r.already_imported ? 'imp' : '' },
        h('td', {}, cb), h('td', {}, rd), h('td', {}, name), h('td', { class: 'mono small-text', text: r.model_id, title: r.model_id }),
        h('td', { class: 'small-text', text: r.context_length ? PDC.fmtInt(r.context_length) : '\u2014' }), h('td', { class: 'small-text muted' }, scanSizeCell(r)),
        h('td', {},
          fitTag,
          r.is_image_model ? h('span', { class: 'tag image', text: '\uD83C\uDFA8 image' }) : null,
          r.already_imported ? h('span', { class: 'tag', text: 'already imported' })
            : r.loaded ? h('span', { class: 'tag act', text: 'loaded' }) : null)));
    });
    box.appendChild(h('div', { class: 'row', style: 'margin:8px 0 4px' }, importKeepDefaultControl('importdefault', SCAN.def === '', SCAN.defaultProfile, function () { SCAN.def = ''; render(); })));
    box.appendChild(h('table', { class: 'scan-table' }, h('thead', {}, head), tbody));
    box.appendChild(h('div', { class: 'row', style: 'margin-top:10px' },
      h('button', {
        class: 'primary',
        text: SCAN.importing ? 'Importing\u2026' : 'Import Selected (' + n + ')',
        disabled: !n || SCAN.importing,
        onclick: function () {
          doImport({
            render: render,
            applyImportedData: function (j) { setSettingsData(j); pickDefaults(); render(); },
          });
        },
      }),
      h('span', { class: 'muted small-text grow', text: 'each import becomes an editable profile, so you can tune per-model limits afterwards' })));
    return box;
  }
  function calibrate(name, mode) {
    return calibrateModal(name, mode, { data: X.data, file: file });
  }
  function calibrateAll() {
    return calibrateAllModal({
      title: t('settings.calall.title', null, 'Calibrate Multiple'),
      runLabel: function (count) { return t('settings.calall.run', { n: count }, 'Calibrate ' + count + ' selected profile(s)'); },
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
      save({ file: X.which, old_name: oldName, new_name: name }, '/api/profiles/rename',
        'Renamed \u201c' + oldName + '\u201d to \u201c' + name + '\u201d.')
        .then(function (j) { if (j && j.ok) { if (X.profile === oldName) X.profile = name; render(); } });
    });
  }
  function gotoProfile(name) { X.profile = name; X.pending = {}; X.tab = 'profiles'; render(); }
  // ----- profiles ----------------------------------------------------------------------
  function scoutSection(f) {
    var org = fileProfileOrganization(f);
    var names = [].concat(org.groups.local, org.groups.hosted, org.groups.image);
    var current = (f.settings || {});
    if (!PAIR.architect || names.indexOf(PAIR.architect) < 0) {
      PAIR.architect = (X.data.active_profile && names.indexOf(X.data.active_profile) >= 0)
        ? X.data.active_profile
        : (current.default_profile && names.indexOf(current.default_profile) >= 0 ? current.default_profile : (names[0] || ''));
    }
    if (!PAIR.scout) {
      PAIR.scout = (current.scout_profile && names.indexOf(current.scout_profile) >= 0) ? current.scout_profile : '__new__';
      PAIR.starter = PAIR.scout === '__new__';
    } else if (PAIR.scout !== '__new__' && names.indexOf(PAIR.scout) < 0) {
      PAIR.scout = (current.scout_profile && names.indexOf(current.scout_profile) >= 0) ? current.scout_profile : '__new__';
    }
    var currentScout = String(current.scout_profile || '').trim();
    var currentArch = String(current.default_profile || PAIR.architect || '').trim();
    var statusText = currentScout
      ? t('settings.pair.paired', { arch: currentArch || '?', scout: currentScout }, 'Paired: ' + (currentArch || '?') + ' + ' + currentScout)
      : t('settings.pair.not_configured', null, 'Not configured');
    var head = h('button', {
      type: 'button', class: 'pair-head', 'aria-expanded': PAIR.open ? 'true' : 'false',
      title: t('settings.pair.toggle_title', null, 'Show or hide the Scout + Architect pairing form'),
      onclick: function () { PAIR.open = !PAIR.open; render(); },
    },
      h('span', { class: 'pair-caret', text: PAIR.open ? '\u25BE' : '\u25B8' }),
      h('b', { text: t('settings.pair.title', null, 'Dual-GPU / Scout + Architect Pairing') }),
      !PAIR.open ? h('span', { class: 'tag pair-status' + (currentScout ? ' act' : ''), text: statusText }) : null,
      h('span', { class: 'grow' }),
      h('span', { class: 'muted small-text', text: PAIR.open ? t('settings.pair.hide', null, 'Hide') : t('settings.pair.configure', null, 'Configure') }));
    var box = h('div', { class: 'note-box pair-box' }, head);
    if (!PAIR.open) return box;
    var archSel = h('select', {}, names.map(function (n) { return h('option', { value: n, text: n }); }));
    archSel.value = PAIR.architect;
    archSel.addEventListener('change', function () { PAIR.architect = archSel.value; });
    var scoutOpts = names.map(function (n) { return [n, n]; });
    scoutOpts.push(['__new__', '\u2795 ' + t('settings.pair.create_starter', null, 'Create a starter Scout profile\u2026')]);
    var scoutSel = h('select', {}, scoutOpts.map(function (o) { return h('option', { value: o[0], text: o[1] }); }));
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
      var tier = h('select', {}, ['tiny', 'small', 'medium'].map(function (v) { return h('option', { value: v, text: v }); }));
      tier.value = PAIR.tier;
      tier.addEventListener('change', function () { PAIR.tier = tier.value; });
      starter.appendChild(h('div', { class: 'form' },
        h('label', { text: t('settings.pair.starter_name', null, 'Scout profile name') }), nm,
        h('label', { text: t('settings.pair.base_url', null, 'Second server base URL') }), base,
        h('label', { text: t('settings.pair.model_id', null, 'Scout model id') }), modelField(model),
        h('label', { text: t('settings.pair.vram', null, 'VRAM (GB)') }), vram,
        h('label', { text: t('settings.pair.tier', null, 'Tier') }), tier));
      starter.appendChild(h('div', { class: 'muted small-text',
        text: t('settings.pair.starter_hint', null, 'Starter default: http://localhost:11434/v1 (Ollama) or :1235/v1 for a second llama.cpp. The endpoint is never probed here, so an offline second GPU can be configured now.') }));
    }
    scoutSel.addEventListener('change', function () { PAIR.scout = scoutSel.value; paintStarter(); });
    paintStarter();
    var msg = h('div', { class: 'muted small-text', text: PAIR.msg || '' });
    var saveLbl = PAIR.busy ? t('settings.pair.saving', null, 'Saving\u2026') : t('settings.pair.save', null, 'Save pairing');
    var saveBtn = h('button', {
      class: 'primary', text: PAIR.busy ? saveLbl : picardText(saveLbl),
      title: PAIR.busy ? null : (picardTitle(saveLbl) || null),
      disabled: PAIR.busy || !names.length || X.which !== 'user',
      onclick: function () {
        var scout = scoutSel.value === '__new__' ? PAIR.newName.trim() : scoutSel.value;
        if (!PAIR.architect || !scout) { PDC.toast(t('settings.pair.pick_error', null, 'Pick an architect and a scout.'), true); return; }
        var payload = { architect: PAIR.architect, scout: scout };
        if (scoutSel.value === '__new__') {
          var error = modelError(PAIR.model);
          if (error) { PDC.toast(error, true); return; }
          payload.create_scout = true; payload.scout_base_url = PAIR.base;
          payload.scout_model = PAIR.model; payload.scout_vram_gb = PAIR.vram; payload.scout_tier = PAIR.tier;
        }
        PAIR.busy = true; PAIR.msg = ''; render();
        PDC.api('/api/settings/scout', payload).then(function (j) {
          PAIR.busy = false;
          if (!j.ok) { PAIR.msg = j.detail || 'could not save the pairing'; render(); return; }
          setSettingsData(j);
          PAIR.msg = 'Paired ' + j.scout.architect + ' (architect) + ' + j.scout.scout + ' (scout).';
          PAIR.scout = j.scout.scout;
          PDC.toast(t('settings.pair.saved', null, 'Scout + Architect pairing saved.'));
          PDC.refreshState(); render();
        }, function () { PAIR.busy = false; PAIR.msg = 'The GUI server did not answer.'; render(); });
      },
    });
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
    var f = file(), org = fileProfileOrganization(f), defName = (f.settings || {}).default_profile || '';
    var calMap = (X.data && X.data.calibration) || {}, dragState = { group: '', name: '' };
    var SORT_CHOICES = [
      ['manual', t('settings.profiles.sort.manual', null, 'Manual order')],
      ['name', t('settings.profiles.sort.name', null, 'Name (A\u2013Z)')],
      ['provider_tier', t('settings.profiles.sort.provider_tier', null, 'Provider / Tier')],
      ['calibration_score', t('settings.profiles.sort.calibration_score', null, 'Calibration score')],
      ['recently_used', t('settings.profiles.sort.recently_used', null, 'Recently used')],
    ];
    function saveGroupOrder(group, nextOrder, nextSortMode) {
      save({ file: X.which, group: group, sort_mode: nextSortMode || 'manual', order: nextOrder },
        '/api/settings/profiles/order', t('settings.profiles.order_saved', null, 'Profile order saved.'));
    }
    function moveProfileInGroup(group, namesList, name, delta) {
      var idx = namesList.indexOf(name), targetIdx = idx + delta;
      if (idx < 0 || targetIdx < 0 || targetIdx >= namesList.length) return;
      var next = namesList.slice();
      next.splice(targetIdx, 0, next.splice(idx, 1)[0]);
      saveGroupOrder(group, next, 'manual');
    }
    var list = h('div', { class: 'plist' });
    [
      { key: 'local', label: t('settings.profiles.group.local', null, 'Local'), empty: t('settings.profiles.empty_local', null, 'No local profiles in this file.'), showEmpty: true },
      { key: 'hosted', label: t('settings.profiles.group.hosted', null, 'Hosted'), empty: t('settings.profiles.empty_hosted', null, 'No hosted profiles in this file.'), showEmpty: true },
      { key: 'image', label: t('settings.profiles.group.image', null, 'Image Generators'), empty: '', showEmpty: false },
    ].forEach(function (gdef) {
      var grp = gdef.key, grpNames = org.groups[grp] || [];
      if (!grpNames.length && !gdef.showEmpty) return;
      var sortSel = h('select', { class: 'small pgroup-sort', 'data-group': grp,
        'aria-label': t('settings.profiles.sort_label', { group: gdef.label }, 'Sort ' + gdef.label + ' profiles') },
        SORT_CHOICES.map(function (c) { return h('option', { value: c[0], text: c[1] }); }));
      sortSel.value = (org.sort && org.sort[grp]) || 'manual';
      sortSel.addEventListener('change', function () {
        save({ file: X.which, group: grp, sort_mode: sortSel.value }, '/api/settings/profiles/order',
          t('settings.profiles.order_saved', null, 'Profile order saved.'));
      });
      var grpList = h('div', { class: 'pgroup-list', 'data-group': grp });
      if (!grpNames.length) grpList.appendChild(h('div', { class: 'tip small-text', text: gdef.empty }));
      else grpNames.forEach(function (n, idx) {
        var cal = calMap[n] || {}, p = f.profiles[n] || {}, model = p.model ? ' (' + p.model + ')' : '', scoreChip = null;
        var imgFailed = cal.is_image_model && !currentCalibration(cal) && !!(cal.image_error || (Array.isArray(cal.notes) && cal.notes.length));
        if (cal.is_image_model) scoreChip = h('span', { class: 'tag image' + (imgFailed ? ' warn' : ''), text: imgFailed ? '\uD83C\uDFA8 \u2717' : '\uD83C\uDFA8', title: calTitle(cal) });
        else if (cal.is_hosted) scoreChip = h('span', { class: 'tag hosted', text: '\u2601', title: calTitle(cal) });
        else if (cal.calibrated) {
          var score = !currentCalibration(cal) ? 'Stale' : cal.calibration_partial ? 'Partial'
            : cal.score_measured === false ? 'Not measured' : '\u2713 ' + Number(cal.card_score || 0).toFixed(2);
          scoreChip = h('span', { class: 'tag ' + (score.startsWith('\u2713') ? 'act' : 'warn'), text: score, title: calTitle(cal) });
        }
        var mvBtn = function (dir, glyph, key, fb) {
          var lbl = t(key, { name: n }, fb);
          return h('button', { type: 'button', class: 'small ghost pmove-btn ' + (dir < 0 ? 'pmove-up' : 'pmove-down'),
            text: glyph, disabled: dir < 0 ? (idx === 0) : (idx === grpNames.length - 1), title: lbl, 'aria-label': lbl,
            onclick: function (e) { e.stopPropagation(); moveProfileInGroup(grp, grpNames, n, dir); } });
        };
        var itemEl = h('div', {
          class: 'pitem' + (n === X.profile ? ' on' : ''), 'data-profile': n, 'data-group': grp,
          draggable: true, tabIndex: 0, role: 'button', 'aria-pressed': n === X.profile ? 'true' : 'false', title: n + model,
          onclick: function () { X.profile = n; X.pending = {}; render(); },
          onkeydown: function (e) { if (e.target === itemEl && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); X.profile = n; X.pending = {}; render(); } },
          ondragstart: function (e) {
            dragState.group = grp; dragState.name = n; itemEl.classList.add('dragging');
            if (e.dataTransfer) { e.dataTransfer.effectAllowed = 'move'; try { e.dataTransfer.setData('text/plain', grp + ':' + n); } catch (err) {} }
          },
          ondragover: function (e) {
            if (dragState.group !== grp || !dragState.name || dragState.name === n) return;
            e.preventDefault(); if (e.dataTransfer) e.dataTransfer.dropEffect = 'move'; itemEl.classList.add('drag-over');
          },
          ondragleave: function () { itemEl.classList.remove('drag-over'); },
          ondrop: function (e) {
            itemEl.classList.remove('drag-over');
            if (dragState.group !== grp || !dragState.name || dragState.name === n) return;
            e.preventDefault();
            var fromIdx = grpNames.indexOf(dragState.name), toIdx = grpNames.indexOf(n);
            dragState.group = ''; dragState.name = '';
            if (fromIdx < 0 || toIdx < 0 || fromIdx === toIdx) return;
            var next = grpNames.slice(); next.splice(toIdx, 0, next.splice(fromIdx, 1)[0]);
            saveGroupOrder(grp, next, 'manual');
          },
          ondragend: function () { dragState.group = ''; dragState.name = ''; itemEl.classList.remove('dragging'); itemEl.classList.remove('drag-over'); },
        },
          h('span', { class: 'pdrag-handle', 'aria-hidden': 'true', text: '\u22EE\u22EE' }),
          h('span', { class: 'pname grow', text: n, title: n + model }),
          ratePill(n), scoreChip,
          n === X.data.active_profile ? h('span', { class: 'tag act', text: 'active' }) : null,
          n === defName ? h('span', { class: 'tag', text: 'default' }) : null,
          h('span', { class: 'pmove-group' }, mvBtn(-1, '\u2191', 'settings.profiles.move_up', 'Move ' + n + ' up'), mvBtn(1, '\u2193', 'settings.profiles.move_down', 'Move ' + n + ' down')));
        grpList.appendChild(itemEl);
      });
      list.appendChild(h('div', { class: 'pgroup', 'data-profile-group': grp },
        h('div', { class: 'pgroup-head' }, h('span', { class: 'pgroup-title', text: gdef.label }), h('span', { class: 'tag', text: String(grpNames.length) }), h('span', { class: 'grow' }), sortSel),
        grpList));
    });
    var side = h('div', {}, list, h('div', { class: 'row', style: 'margin-top:8px' },
      h('button', { class: 'small', text: '+ New', onclick: newProfile }),
      h('button', { class: 'small', text: 'Duplicate', disabled: !X.profile, onclick: dupProfile }),
      h('button', { class: 'small', text: t('gui.rename', null, 'Rename'), disabled: !X.profile, title: t('settings.profile.rename_title', null, 'Rename this profile (the default-profile and role references follow it)'), onclick: function () { renameProfileNamed(X.profile); } }),
      h('button', { class: 'small danger', text: t('gui.delete', null, 'Delete'), disabled: !X.profile, onclick: delProfile }),
      h('button', { class: 'small', text: t('settings.profile.add_hosted', null, '+ Add Hosted Provider\u2026'), onclick: function () { openHostedDialog(hcRender); },
        title: t('settings.profile.add_hosted_title', null, 'Connect a hosted API key, verify it live, and import its models as profiles') })));
    return h('div', {}, scoutSection(f), h('div', { class: 'set-layout' }, side,
      X.profile ? profileForm(f.profiles[X.profile] || {}) : h('div', { class: 'tip', text: 'Create a profile to point pedacito at a model.' })));
  }
  function askName(title, initial, then) {
    var inp = h('input', { type: 'text', value: initial || '', class: 'grow', placeholder: 'e.g. qwen-27b' });
    PDC.modal(title, h('div', { class: 'row' }, inp), [{ label: 'Cancel' }, { label: 'OK', primary: true, onclick: function () { then(inp.value.trim()); } }], { narrow: true });
    setTimeout(function () { inp.focus(); }, 30);
  }
  function newProfile() {
    var profile = h('input', { type: 'text', placeholder: 'Profile name' });
    var model = h('input', { type: 'text', placeholder: 'Model ID as reported by the server' });
    var url = h('input', { type: 'text', value: 'http://localhost:1234/v1' });
    PDC.modal('New profile', h('div', { class: 'form' },
      h('label', { text: 'Profile name' }), profile,
      h('label', { text: 'Server URL' }), url,
      h('label', { text: 'Model' }), model), [
      { label: 'Cancel' },
      { label: 'Create profile', primary: true, onclick: function () {
        var name = profile.value.trim();
        var error = modelError(model.value);
        if (!name || !url.value.trim() || error) {
          PDC.toast(error || 'Enter the profile name and server URL.', true);
          return false;
        }
        save({ file: X.which, action: 'create', name: name, values: { base_url: url.value.trim(), model: model.value.trim() } },
          '/api/settings/profile', 'Profile created.').then(function (j) { if (j.ok) { X.profile = name; render(); } });
      } },
    ], { narrow: true });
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
    if ('model' in changes) {
      var offered = Array.from(X.body.querySelectorAll('#modelOptions option'), function (o) { return o.value; });
      var error = modelError(changes.model, offered);
      if (error) { PDC.toast(error, true); return Promise.resolve({ ok: false }); }
      changes.model = changes.model.trim();
    }
    return save({ file: X.which, profile: profile || null, changes: changes, removes: removes }, '/api/settings/set');
  }
  function profileControl(form, key, body) {
    var item = schemaItem(key); if (!item) return;
    var pend = pendingFor(key);
    var cur = pend !== undefined ? (pend === null ? undefined : pend)
      : (key === 'api_key' ? undefined : body[key]);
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
    form.appendChild(key === 'model' ? modelField(el, h('datalist', { id: 'modelOptions' })) : el);
    var helpText = item.help || '';
    if (key === 'thinking_level') {
      var tspec = profileThinkingSpec();
      if (tspec && tspec.ui_hint) helpText = helpText ? (helpText + ' \u2014 ' + tspec.ui_hint) : tspec.ui_hint;
    }
    if (helpText) form.appendChild(h('div', { class: 'help', text: helpText.length > 200 ? helpText.slice(0, 197) + '\u2026' : helpText }));
  }
  function profileForm(body) {
    var name = X.profile;
    var ovr = h('div', { class: 'form' });
    REASONING.forEach(function (key) { profileControl(ovr, key, body); });
    var form = h('div', { class: 'form' });
    COMMON.forEach(function (key) { profileControl(form, key, body); });
    var result = h('div', { class: 'muted small-text', style: 'margin-top:8px' });
    var probeId = 0;
    var dl = form.querySelector('#modelOptions');
    form.addEventListener('input', function (e) {
      if (!['base_url', 'api_key'].includes(e.target.dataset.settingKey)) return;
      probeId++;
      if (dl) PDC.clear(dl);
      result.textContent = '';
    });
    var extras = Object.keys(body).filter(function (k) {
      return COMMON.indexOf(k) < 0 && REASONING.indexOf(k) < 0 && PRICE_KEYS.indexOf(k) < 0 && k.charAt(0) !== '_' && k !== 'sort_order' && k !== 'model_size_bytes';
    });
    var adv = h('div', { style: 'margin-top:14px' });
    if (extras.length) {
      adv.appendChild(h('div', { class: 'muted small-text', text: 'Other overrides set in this profile:' }));
      extras.forEach(function (k) {
        var v = body[k];
        adv.appendChild(h('div', { class: 'row small-text' }, h('code', { text: k }),
          h('span', { class: 'muted grow mono', text: typeof v === 'object' ? JSON.stringify(v) : String(v) }),
          h('button', { class: 'ghost small', text: 'remove', onclick: function () { X.pending = {}; X.pending[k] = null; commit(name); } })));
      });
    }
    var mkDefault = h('button', { text: 'Make default', onclick: function () {
      save({ file: X.which, profile: null, changes: { default_profile: name } }, '/api/settings/set', '"' + name + '" is now the default profile.');
    } });
    var cal = ((X.data && X.data.calibration) || {})[name] || {};
    var evInfo = benchmarkEvidenceInfo(benchmarkEvidenceForProfile(name, cal, body, X.data), t);
    var evRow = evInfo ? h('div', { class: 'muted small-text', style: 'margin:0 0 8px;display:flex;gap:6px;align-items:center;flex-wrap:wrap;overflow-wrap:anywhere' }, benchmarkEvidenceChip(evInfo, h), h('span', { text: benchmarkEvidenceLine(evInfo), title: evInfo.title })) : null;
    var calCh = (currentCalibration(cal) && !cal.is_hosted && !cal.is_image_model) ? (cal.card_choices || {}) : null;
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
    return h('div', {}, pricingRatesSection({ data: X.data, profilesOf: file, pending: X.pending, setPending: setPending, save: save, which: X.which }, name, body),
      h('div', { class: 'ovr-group' },
        h('div', { class: 'ovr-head' },
          h('b', { text: 'Reasoning & Execution Overrides' }),
          h('span', { class: 'muted small-text', text: 'how this model thinks and lands edits \u2014 blank fields use the calibrated card (if present), else universal defaults' })),
        evRow, calBanner, ovr),
      h('div', { class: 'ovr-group' },
        h('div', { class: 'ovr-head' }, h('b', { text: 'Connection & Capabilities' })),
        form),
      adv, result,
      h('div', { class: 'row', style: 'margin-top:12px' },
        h('button', { id: 'savePending', class: 'primary', text: 'No changes', disabled: true, onclick: function () { commit(name); } }),
        (cal.is_hosted || String(body.tier || '').toLowerCase() === 'hosted') && X.which === 'user' ? hostedRescanButton(name, hcRender) : null,
        h('button', { text: 'Test connection', onclick: function () {
          var url = X.pending.base_url !== undefined && X.pending.base_url !== null ? X.pending.base_url : (body.base_url || (X.data.resolved.base_url || {}).value || '');
          var key = X.pending.api_key || '';
          var id = ++probeId;
          if (dl) PDC.clear(dl);
          result.textContent = 'Testing ' + url + '\u2026';
          PDC.api('/api/settings/models', { base_url: url, api_key: key, file: X.which, profile: name }).then(function (j) {
            if (id !== probeId || !form.isConnected) return;
            if (!j || !j.ok) { result.textContent = '\u2717 ' + ((j && j.error) || 'probe failed'); return; }
            if (dl) j.models.forEach(function (m) { dl.appendChild(h('option', { value: m })); });
            var want = X.pending.model || body.model;
            result.textContent = '\u2713 reachable \u2014 ' + j.models.length + ' model(s) (offered in the model box): ' + j.models.slice(0, 8).join(', ') +
              (want && j.models.indexOf(want) < 0 ? '\n\u26A0 "' + want + '" is not in that list.' : '');
            result.style.whiteSpace = 'pre-wrap';
          }).catch(function () {
            if (id !== probeId) return;
            result.textContent = '\u2717 Could not reach the GUI server.';
          });
        } }),
        mkDefault));
  }
  // ----- named MCP servers -----------------------------------------------------------
  function addMcpRecipe(recipeName) {
    if (!recipeName) return;
    PDC.api('/api/mcp/recipes/add', { name: recipeName, file: 'user' }).then(function (j) {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not add MCP recipe.', true); return; }
      resetMcp(j);
      var envNote = (j.env_keys && j.env_keys.length) ? (' Set ' + j.env_keys.join(', ') + ' in your environment.') : '';
      PDC.toast('Added MCP recipe "' + recipeName + '" (trusted = false).' + envNote);
      try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
      PDC.refreshState(); render();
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
    resetMcp(MCP.data);
    render();
    return PDC.api('/api/mcp/servers', payload).then(function (j) {
      if (!j.ok) { PDC.toast(j.detail || 'could not save the MCP server', true); return j; }
      resetMcp(j);
      PDC.toast(okMsg || ('MCP server "' + (j.saved || payload.name) + '" saved.'));
      try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
      PDC.refreshState(); render();
      return j;
    });
  }
  function mcpTab() {
    if (!MCP.data && !MCP.loading && !MCP.err) loadMcp(render);
    var box = h('div', {});
    box.appendChild(h('div', { class: 'note-box' },
      h('b', { text: 'Named MCP servers' }),
      h('div', { class: 'small-text',
        text: 'Each [mcp_servers.<name>] table adds one external tool server. Gather injects only the tools that match the current task, and every call goes through the mcp_call action. Servers are written to the user config; a project file needs trust first.' })));
    if (MCP.err) box.appendChild(h('div', { class: 'note-box err', text: MCP.err }));
    if (MCP.loading || !MCP.data) {
      box.appendChild(MCP.err ? h('button', { text: 'Retry', onclick: function () { loadMcp(render); render(); } })
        : h('div', { class: 'tip', text: 'Loading the MCP servers\u2026' }));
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
      class: 'small', id: 'mcpRecipeAddBtn', text: t('settings.mcp.recipe_add', null, 'Add Recipe'),
      onclick: function () { if (recipeSel.value) addMcpRecipe(recipeSel.value); },
    });
    box.appendChild(h('div', { class: 'row', style: 'margin:10px 0;flex-wrap:wrap;gap:6px' },
      h('button', { class: 'primary', text: '+ Add MCP server\u2026', onclick: function () { openMcpEditor(null, saveMcp); } }),
      recipeSel, addRecipeBtn,
      h('button', { class: 'small', text: 'Refresh tools', onclick: function () { loadMcp(render); render(); } }),
      h('span', { class: 'muted small-text grow',
        text: MCP.data.enabled ? (servers.length + ' server(s) configured') : 'enable_mcp = false: named servers are off' }),
      h('span', { class: 'mono muted small-text', text: MCP.data.user_config || '' })));
    renderMcpServers(box, { mcpPayload: mcpPayload, saveMcp: saveMcp, render: render });
    return box;
  }
  function autotuneTab() {
    return renderAutotuneTab({
      data: X.data, file: file, render: render,
      setPairResult: function (j) { setSettingsData(j); PAIR.msg = 'Paired ' + j.scout.architect + ' + ' + j.scout.scout + '.'; },
      applyPayload: function (p) { setSettingsData(p); X.pending = {}; },
    });
  }
  function updatesTab() {
    if (!UPD.loaded && !UPD.busy) loadUpdateState(UPD, render);
    var data = UPD.data || {};
    var info = data.update || null;
    var enabled = data.check_for_updates !== false;
    var installed = (info && info.current) || data.current || 'unknown';
    var latest = (!enabled || !(info && info.ok)) ? '\u2014' : info.latest;
    var when = checkedAtText(info && info.checked_at);
    var source;
    if (!enabled) source = 'Update checks are disabled, so no answer was requested (no network call).';
    else if (!info) source = 'No check has landed in this session yet.';
    else if (info.detail === 'offline') source = 'PyPI was unreachable (offline); nothing was changed.';
    else if (info.detail === 'disabled') source = 'Update checks are disabled, so no answer was requested (no network call).';
    else if (info.ok && info.cached) source = '24 h cache' + (when ? ' \u2014 checked ' + when : '') + '.';
    else if (info.ok) source = 'fresh check' + (when ? ' \u2014 checked ' + when : '') + '.';
    else source = 'No answer yet.';
    var status;
    if (!enabled) status = 'Enable check_for_updates to see whether a newer release exists.';
    else if (info && info.ok && info.update_available) status = 'Pedacito v' + info.latest + ' is available \u2014 you have ' + installed + '.';
    else if (info && info.ok) status = 'You are up to date.';
    else if (info && info.detail === 'offline') status = 'Could not reach PyPI. Try again when online.';
    else status = 'Run a manual check to compare with the latest release.';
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
              disabled: !enabled || UPD.busy, onclick: function () { checkUpdateNow(UPD, render); } }))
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
          onclick: function () { checkUpdateNow(UPD, render); } }),
        h('span', { class: 'muted small-text grow', text: status })),
      info && enabled && info.ok && info.update_available && info.instructions
        ? h('div', { class: 'note-box', style: 'margin-top:10px' },
            h('b', { text: 'Upgrade' }),
            h('div', { class: 'small-text', text: info.instructions }))
        : null,
      UPD.err ? h('div', { class: 'note-box err', text: UPD.err }) : null,
      renderDepsSection(DEPS, render),
      catalogSection(CAT, render));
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
          var src = set !== undefined ? 'set here' : (cal ? cal.label : ((res.source || 'default').replace(/\s*\(.*$/, '') || 'default'));
          var row = h('div', { class: 'set-row' });
          row.appendChild(h('span', { class: 'name', text: it.name, title: it.help }));
          var pending = pendingFor(it.name);
          var shown = pending !== undefined ? (pending === null ? undefined : pending) : (X.target ? set : universalValue(it));
          row.appendChild(control(it, shown, function (v) { setPending(it.name, v, row); },
            placeholderFor(it), X.target ? inheritLabel(it) : null));
          if (it.secret && secretSetHere(it.name, X.target)) {
            row.appendChild(h('button', {
              class: 'small danger', type: 'button', text: t('settings.secret.clear', null, 'Clear'),
              title: t('settings.secret.clear_title', null, 'Remove this stored key'),
              onclick: function () { setPending(it.name, null, row); fill(); },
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
    return h('div', {}, routerCard(X.data, save), h('div', { class: 'row', style: 'margin-bottom:8px' }, h('span', { class: 'muted', text: 'Apply to:' }), targetSel, search, saveBtn),
      h('div', { class: 'muted small-text', style: 'margin-bottom:6px', text: X.target
        ? 'A blank box means "not set here" \u2014 the profile inherits the universal value the control names (the badge on the right says where each value comes from). Clearing a box removes the override from the file.'
        : 'Universal settings always show the value that applies (the file\u0027s own value, else the effective one, else the built-in default \u2014 the badge on the right says which). Clearing a box removes the key from the file and restores the default.' }), holder);
  }
  // ----- raw ---------------------------------------------------------------------------
  function rawTab() {
    var f = file();
    var hasDraft = X.rawDraft && X.rawDraft[X.which] !== null && X.rawDraft[X.which] !== undefined;
    var initialText = hasDraft ? X.rawDraft[X.which] : (f.text || '');
    var ta = h('textarea', { id: 'rawText', spellcheck: false, value: initialText });
    ta.addEventListener('input', function () {
      if (!X.rawDraft) X.rawDraft = {};
      X.rawDraft[X.which] = (ta.value === (f.text || '')) ? null : ta.value;
    });
    var conflict = (X.rawConflict && X.rawConflict.which === X.which) ? X.rawConflict : null;
    var conflictBox = null;
    if (conflict) {
      var revNote = (conflict.expectedRevision || conflict.currentRevision)
        ? ' (' + (conflict.expectedRevision ? conflict.expectedRevision.slice(0, 8) : '?')
          + ' \u2192 ' + (conflict.currentRevision ? conflict.currentRevision.slice(0, 8) : '?') + ')'
        : '';
      var es = PDC.lang === 'es';
      var compareEl = conflict.showCompare
        ? h('div', { id: 'rawConflictCompare', style: 'display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin-top:8px' },
            h('div', { class: 'note-box', style: 'margin:0' },
              h('div', { class: 'small-text', style: 'font-weight:600;margin-bottom:4px',
                text: es ? 'En disco ahora (redactado)' : 'Current on disk (redacted)' }),
              h('pre', { id: 'rawConflictDisk', class: 'mono small-text',
                style: 'margin:0;max-height:140px;overflow:auto;white-space:pre-wrap',
                text: conflict.currentText || '' })),
            h('div', { class: 'note-box', style: 'margin:0' },
              h('div', { class: 'small-text', style: 'font-weight:600;margin-bottom:4px',
                text: es ? 'Tu borrador sin guardar (redactado)' : 'Your unsaved buffer (redacted)' }),
              h('pre', { id: 'rawConflictDraft', class: 'mono small-text',
                style: 'margin:0;max-height:140px;overflow:auto;white-space:pre-wrap',
                text: ta.value })))
        : null;
      conflictBox = h('div', { id: 'rawConflictBanner', class: 'note-box err', role: 'alert', style: 'margin-bottom:8px' },
        h('div', { class: 'small-text', text: conflict.detail + revNote }),
        h('div', { class: 'row', style: 'margin-top:6px;gap:6px;flex-wrap:wrap' },
          h('button', {
            id: 'rawCompareBtn', type: 'button', class: 'small',
            text: conflict.showCompare
              ? (es ? 'Ocultar comparaci\u00f3n' : 'Hide comparison')
              : (es ? 'Comparar' : 'Compare'),
            onclick: function () { conflict.showCompare = !conflict.showCompare; render(); },
          }),
          h('button', {
            id: 'rawReloadBtn', type: 'button', class: 'small',
            text: es ? 'Recargar desde disco' : 'Reload disk version',
            onclick: function () {
              if (X.rawDraft) X.rawDraft[X.which] = null;
              X.rawConflict = null;
              PDC.api('/api/settings').then(function (d) {
                if (X && d && d.ok !== false && Array.isArray(d.schema)) { setSettingsData(d); pickDefaults(); render(); }
                else if (X) showSettingsLoadError(X, (d && (d.detail || d.error)) || t('settings.load_failed', null, 'Could not load settings.'));
              }).catch(function () {
                f.text = conflict.currentText;
                f.revision = conflict.currentRevision;
                render();
              });
            },
          }),
          h('button', {
            id: 'rawOverwriteBtn', type: 'button', class: 'small danger',
            text: es ? 'Sobrescribir con mis cambios' : 'Overwrite with my edits',
            onclick: function () {
              save({
                file: X.which,
                text: ta.value,
                revision: conflict.currentRevision || '',
              }, '/api/settings/raw', 'Config file saved.');
            },
          })),
        compareEl);
    }
    var msg = h('div', { class: 'muted small-text', style: 'margin-top:6px', text: 'Saved edits are checked with the same rules the loader uses; the previous file is kept as ' + (f.path || '') + '.bak.' });
    return h('div', {}, conflictBox, ta, msg, h('div', { class: 'row', style: 'margin-top:8px' },
      h('button', {
        id: 'rawSaveBtn', class: 'primary',
        text: picardText('Validate & save'),
        title: picardTitle('Validate & save') || null,
        onclick: function () {
          save({
            file: X.which,
            text: ta.value,
            revision: f.revision || '',
          }, '/api/settings/raw', 'Config file saved.');
        },
      }),
      h('button', {
        id: 'rawRevertBtn', text: 'Revert',
        onclick: function () {
          if (X.rawDraft) X.rawDraft[X.which] = null;
          X.rawConflict = null;
          ta.value = f.text || '';
          render();
        },
      })),
      resetBox());
  }
  function resetBox() {
    var resetTitle = t('settings.reset.title', null, 'Reset to baseline defaults');
    return h('div', { class: 'reset-box' },
      h('b', { text: resetTitle }),
      h('div', { class: 'small-text', text: t('settings.reset.desc', null, 'Start over from the settings pedacito recommends for a local GPU: every profile and every hand-edited value in the user config is removed, the tuned defaults are written back, and the file you have now is kept as config.toml.reset.<date>.bak. Project settings are not touched.') }),
      h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', { class: 'danger small', disabled: X.which !== 'user', onclick: function () {
          PDC.confirm(
            t('settings.reset.confirm', null, 'Reset the user config to the recommended baseline?\n\nAll profiles are removed and your current settings are replaced by the defaults pedacito recommends for a local GPU. The file as it stands is saved first as config.toml.reset.<date>.bak, so this can be undone.'),
            t('settings.reset.confirm_ok', null, 'Reset it'), true).then(function (ok) {
            if (!ok) return;
            PDC.api('/api/settings/reset', {}).then(function (j) {
              if (!j || !j.ok) { PDC.toast((j && j.detail) || t('settings.reset.failed', null, 'Could not reset the configuration.'), true); return; }
              setSettingsData(j); X.which = 'user'; X.profile = ''; X.pending = {}; X.rawDraft = {}; X.rawConflict = null; pickDefaults(); render();
              PDC.toast(t('settings.reset.done', { backup: j.backup || '' }, 'Reset done. Backup: ' + (j.backup || '')));
              try { localStorage.setItem('pedacito_settings_sync', String(Date.now())); } catch (e) {}
              PDC.refreshState();
            }).catch(function () { PDC.toast(t('errors.connection_failed', null, 'Could not reach the server.'), true); });
          });
        } }, resetTitle),
        X.which !== 'user' ? h('span', { class: 'muted small-text', text: t('settings.reset.switch_user', null, 'switch to the user config to reset it') }) : null));
  }
})();
