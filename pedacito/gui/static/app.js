// pedacito gui -- the Preact + HTM workspace.
//
// vendor.js is the vendored `htm/preact/standalone` bundle (no CDN, no npm at
// run time). Everything renders declaratively from one store: Server-Sent
// Events mutate the store, `emit()` schedules a re-render, and Preact's keyed
// diff updates text nodes in place -- so input focus, scroll positions and
// open dropdowns survive live updates. Model-written text always becomes
// vnodes / text, never innerHTML.
import { html, render, useState, useEffect, useRef, useMemo, useCallback } from './vendor.js';

import { ALLOWED_IMAGE_MIMES, AssistantMsg, Composer, FoldMsg, Hello, MAX_IMAGE_ATTACHMENTS, MAX_IMAGE_ATTACH_BYTES, MessageList, MessageView, OptField, QuestionCard, ReviewCard, SystemMsg, UserMsg, attachFiles, clearContextSuggest, contextMention, ctxSuggestTimer, handlePromptPaste, inputEl, insertPinned, makeImageThumb, openRulesDialog, refinePrompt, removePinned, requestContextSuggest, stick, toggleCreative, undoRefine } from './views/chat.js';
import { ActivityPane, CalibrationBadge, InterleavedFeed, LlmHeartbeat, PlanPane, TelemetryBar, actParts, applyPlanPayload, calChoicesTip, ilvBrief, loadPlan, loadPromptReport, planEdit, savePlan, tuneTip } from './views/plan.js';
import { ReviewPane, branchFromCheckpoint, codeLine, cpTime, decide, editBox, fetchCheckpoints, fileHunks, hselOf, loadCheckpoints, loadDiffFile, loadReview, markedCells, openArena, openCheckpointsDialog, openGitDialog, restoreCheckpoint, setDiffMode, toggleEdit, toggleFileSel, toggleHunk, uniLine } from './views/review.js';
import { AGENT_ACTIVE, HardwareBadge, _gb, _gbShort, _memCompact, _memText, agentsDialog, procsDialog, serversDialog } from './views/agents.js';

// ------------------------------------------------------------------ helpers ---
const $ = (id) => document.getElementById(id);
const PDC = window.PDC = {};
PDC.remote = null;   // {token, csrf} after pairing with a remote workspace

function h(tag, props) {                    // plain-DOM builder (modals, term)
  const el = document.createElement(tag);
  const p = props || {};
  Object.keys(p).forEach((k) => {
    const v = p[k];
    if (v == null || v === false) return;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.slice(0, 2) === 'on') el.addEventListener(k.slice(2), v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (k === 'style') el.style.cssText = v;
    else if (k in el && k !== 'list') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  });
  for (let i = 2; i < arguments.length; i++) add(el, arguments[i]);
  return el;
}
function add(el, kid) {
  if (kid == null || kid === false) return;
  if (Array.isArray(kid)) { kid.forEach((k) => add(el, k)); return; }
  el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
}
const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };

PDC.h = h; PDC.$ = $; PDC.clear = clear;

PDC.api = (path, body, method) => {
  const headers = {};
  if (body !== undefined || method) headers['Content-Type'] = 'application/json';
  // The GUI tab this page is showing. The default tab stays header-free, so
  // a single-session page sends exactly the requests it always did.
  if (S.activeSessionId && S.activeSessionId !== GUI_DEFAULT_SESSION) {
    headers['X-Pedacito-Session'] = S.activeSessionId;
  }
  // A paired remote/PWA session attaches its short-lived bearer + CSRF token
  // to every request (kept in memory only, never persisted or cached).
  if (PDC.remote && PDC.remote.token) {
    headers['Authorization'] = 'Bearer ' + PDC.remote.token;
    if (PDC.remote.csrf) headers['X-Pedacito-CSRF'] = PDC.remote.csrf;
  }
  const opts = body === undefined && !method
    ? { method: 'GET', headers }
    : { method: method || 'POST', headers, body: JSON.stringify(body || {}) };
  return fetch(path, opts).then((r) => r.json().then(
    (j) => { j._status = r.status; return j; },
    () => ({ ok: false, detail: 'bad response', _status: r.status })));
};

PDC.toast = (text, isErr) => {
  const t = h('div', { class: 'toast' + (isErr ? ' err' : ''), text: text });
  $('toast').appendChild(t);
  setTimeout(() => t.remove(), isErr ? 7000 : 3500);
};

PDC.fmtInt = (n) => Number(n || 0).toLocaleString();
PDC.fmtTokens = (n) => {
  n = Number(n || 0);
  return n >= 10000 ? (n / 1000).toFixed(1) + 'k' : String(n);
};

// Captain Picard Mode: relabels primary action buttons to 'Make it so.' while
// preserving the original semantic label in the button's title tooltip.
PDC.isPicardMode = () => !!(S && S.status && S.status.picard_mode);
PDC.picardText = (normalText) => PDC.isPicardMode() ? PDC.t('picard.action', null, 'Make it so.') : normalText;
PDC.picardTitle = (normalText, baseTitle) => {
  if (!PDC.isPicardMode()) return baseTitle || '';
  const sem = String(normalText || '').trim();
  const base = String(baseTitle || '').trim();
  if (!sem) return base;
  if (!base) return sem;
  return base.toLowerCase().indexOf(sem.toLowerCase()) >= 0 ? base : (sem + ' \u2014 ' + base);
};

// ------------------------------------------------------------------- i18n ----
// All seven UI catalogs the server ships (/api/i18n -> i18n.SUPPORTED_LANGUAGES).
// The switcher and PDC.setLang accept every one of them, not just EN/ES.
const SUPPORTED_LANGS = ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh'];
const LANG_LABELS = {
  en: 'English', es: 'Espa\u00f1ol', fr: 'Fran\u00e7ais', de: 'Deutsch',
  'pt-br': 'Portugu\u00eas (BR)', ja: '\u65e5\u672c\u8a9e', zh: '\u4e2d\u6587',
};
const LANG_CODES = { en: 'EN', es: 'ES', fr: 'FR', de: 'DE', 'pt-br': 'PT-BR', ja: 'JA', zh: 'ZH' };
function normalizeLang(lang) {
  const code = String(lang || '').trim().toLowerCase();
  return SUPPORTED_LANGS.indexOf(code) >= 0 ? code : 'en';
}
PDC.lang = normalizeLang(document.documentElement.lang);
PDC.i18n = { en: {}, es: {}, fr: {}, de: {}, 'pt-br': {}, ja: {}, zh: {} };
PDC.supportedLangs = SUPPORTED_LANGS;
PDC.t = (key, vars, fallback) => {
  const cat = PDC.i18n[PDC.lang] || {};
  const en = PDC.i18n.en || {};
  let text = (cat[key] !== undefined && cat[key] !== '') ? cat[key]
    : (en[key] !== undefined && en[key] !== '') ? en[key]
    : (fallback !== undefined ? fallback : key);
  if (vars && typeof vars === 'object') {
    text = String(text).replace(/\{([A-Za-z0-9_]+)\}/g, (m, k) => (
      Object.prototype.hasOwnProperty.call(vars, k) && vars[k] !== undefined && vars[k] !== null
        ? String(vars[k]) : m
    ));
  }
  return text;
};
PDC.setLang = (lang, persist) => {
  const code = normalizeLang(lang);
  PDC.lang = code;
  document.documentElement.lang = code;
  try { localStorage.setItem('pedacito_lang', code); } catch (e) {}
  emit();
  if (typeof PDC.rerenderSettings === 'function') {
    try { PDC.rerenderSettings(); } catch (e) {}
  }
  if (persist !== false) {
    PDC.api('/api/settings/language', { language: code }).then((j) => {
      if (j && j.catalogs) {
        PDC.i18n = j.catalogs;
        emit();
        if (typeof PDC.rerenderSettings === 'function') {
          try { PDC.rerenderSettings(); } catch (e) {}
        }
      }
      if (j && !j.ok) PDC.toast(j.detail || PDC.t('errors.unknown', null, 'Something went wrong.'), true);
    }, () => {});
  }
};
function loadI18n() {
  return PDC.api('/api/i18n').then((j) => {
    if (!j || !j.ok) return;
    if (j.catalogs) PDC.i18n = j.catalogs;
    if (Array.isArray(j.supported) && j.supported.length) PDC.supportedLangs = j.supported;
    let saved = '';
    try { saved = localStorage.getItem('pedacito_lang') || ''; } catch (e) {}
    const serverLang = normalizeLang(j.lang);
    const next = SUPPORTED_LANGS.indexOf(saved) >= 0 ? saved : serverLang;
    if (next !== PDC.lang) {
      PDC.lang = next;
      document.documentElement.lang = next;
    }
    emit();
    if (typeof PDC.rerenderSettings === 'function') {
      try { PDC.rerenderSettings(); } catch (e) {}
    }
  }, () => {});
}

// Built-in hosted-provider catalog. settings.js seeds its "Add Hosted
// Provider" dialog from this immediately, so the provider selector renders
// even before (or if) GET /api/providers/presets ever answers; the server's
// reply replaces it when it arrives. Mirrors providers.provider_presets() --
// the registry is the one source of truth, and settings_api.CLOUD_PROVIDERS is
// exactly that tuple -- so if a preset is added or renamed there, change it
// here too.
// The dialog probes the chosen provider live (POST /api/providers/probe) and
// imports each ticked model as a profile NAMED AFTER THE MODEL, not the
// vendor (POST /api/providers/import).
PDC.FALLBACK_PROVIDER_CATALOG = [
  { id: 'anthropic', label: 'Claude (Anthropic)', provider: 'anthropic',
    base_url: 'https://api.anthropic.com/v1', api_key_env: 'ANTHROPIC_API_KEY',
    suggest: 'claude', context_tokens: 200000,
    models: ['claude-sonnet-4-5', 'claude-haiku-4-5', 'claude-opus-4-5', 'claude-sonnet-4-6', 'claude-opus-4-6'] },
  { id: 'openai', label: 'ChatGPT (OpenAI)', provider: 'openai',
    base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY',
    suggest: 'openai', context_tokens: 400000,
    models: ['gpt-5.4', 'gpt-5.4-mini', 'o4-mini', 'o3', 'o3-mini', 'gpt-4.1', 'gpt-4.1-mini'] },
  { id: 'deepseek', label: 'DeepSeek', provider: 'openai',
    base_url: 'https://api.deepseek.com/v1', api_key_env: 'DEEPSEEK_API_KEY',
    suggest: 'deepseek', context_tokens: 128000,
    models: ['deepseek-chat', 'deepseek-reasoner', 'deepseek-v4', 'deepseek-v4-flash'] },
  { id: 'qwen', label: 'Qwen (DashScope)', provider: 'openai',
    base_url: 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1',
    api_key_env: 'DASHSCOPE_API_KEY', suggest: 'qwen', context_tokens: 256000,
    models: ['qwen3-coder-plus', 'qwen3.8-flash', 'qwen-max', 'qwen-plus', 'qwen-flash'] },
  { id: 'gemini', label: 'Google Gemini', provider: 'gemini',
    base_url: 'https://generativelanguage.googleapis.com/v1beta',
    api_key_env: 'GEMINI_API_KEY', suggest: 'gemini', context_tokens: 1000000,
    models: ['gemini-2.5-pro', 'gemini-2.5-flash', 'gemini-3-pro', 'gemini-3-flash'] },
  { id: 'openrouter', label: 'OpenRouter', provider: 'openai',
    base_url: 'https://openrouter.ai/api/v1', api_key_env: 'OPENROUTER_API_KEY',
    suggest: 'openrouter', context_tokens: 200000,
    models: ['deepseek/deepseek-chat', 'qwen/qwen3-coder', 'anthropic/claude-sonnet-4-5', 'google/gemini-2.5-pro'] },
  { id: 'strata', label: 'Strata / Avalon (Local MoE)', provider: 'strata',
    base_url: 'http://127.0.0.1:8080/v1', api_key_env: 'STRATA_API_KEY',
    suggest: 'strata', context_tokens: 131072, models: [] },
];

// ------------------------------------------------------------------- modal ---
let modalSeq = 0;
PDC.modal = (title, body, buttons, opts) => {
  opts = opts || {};
  const overlay = h('div', { class: 'overlay' });
  const close = () => { overlay.remove(); document.removeEventListener('keydown', onKey); if (opts.onClose) opts.onClose(); };
  const onKey = (e) => { if (e.key === 'Escape' && !opts.locked) close(); };
  const foot = h('div', { class: 'modal-foot' });
  (buttons || []).forEach((b) => {
    const usePicard = !!(b.primary && !b.danger && !b.noPicard);
    const shownLabel = usePicard ? PDC.picardText(b.label) : b.label;
    const shownTitle = usePicard ? PDC.picardTitle(b.label, b.title) : (b.title || '');
    foot.appendChild(h('button', {
      class: b.primary ? 'primary' : (b.danger ? 'danger' : ''), text: shownLabel,
      title: shownTitle || null,
      onclick: () => { const keep = b.onclick && b.onclick(close); if (keep !== false && !b.stay) close(); }
    }));
  });
  const titleId = 'modalTitle-' + (++modalSeq);
  const box = h('div', {
    class: 'modal' + (opts.narrow ? ' narrow' : '') + (opts.wide ? ' wide' : ''),
    role: 'dialog',
    'aria-modal': 'true',
    'aria-labelledby': titleId,
  },
    h('div', { class: 'modal-head' }, h('h3', { id: titleId, text: title }),
      opts.locked ? null : h('button', { class: 'ghost', text: '\u2715', onclick: close })),
    h('div', { class: 'modal-body' }, body),
    (buttons && buttons.length) ? foot : null);
  overlay.appendChild(box);
  if (!opts.locked) {
    overlay.addEventListener('mousedown', (e) => { if (e.target === overlay) close(); });
  }
  document.addEventListener('keydown', onKey);
  document.body.appendChild(overlay);
  return { close: close, box: box, body: box.querySelector('.modal-body') };
};

PDC.confirm = (text, okLabel, danger) => new Promise((resolve) => {
  let done = false;
  const semLabel = okLabel || 'OK';
  PDC.modal('Please confirm', h('p', { text: text, style: 'white-space:pre-wrap;margin:0' }), [
    { label: 'Cancel', onclick: () => { done = true; resolve(false); } },
    { label: PDC.picardText(semLabel), title: PDC.picardTitle(semLabel), primary: !danger, danger: !!danger, onclick: () => { done = true; resolve(true); } }
  ], { narrow: true, onClose: () => { if (!done) resolve(false); } });
});

PDC.prompt = (title, initial, okLabel, placeholder) => new Promise((resolve) => {
  let done = false;
  const semLabel = okLabel || 'OK';
  const inp = h('input', { type: 'text', value: initial || '', class: 'grow', placeholder: placeholder || '' });
  const m = PDC.modal(title || 'Prompt', h('div', { class: 'row' }, inp), [
    { label: 'Cancel', onclick: () => { done = true; resolve(null); } },
    { label: PDC.picardText(semLabel), title: PDC.picardTitle(semLabel), primary: true, onclick: () => { done = true; resolve(inp.value.trim()); } }
  ], { narrow: true, onClose: () => { if (!done) resolve(null); } });
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); done = true; m.close(); resolve(inp.value.trim()); }
  });
  setTimeout(() => { inp.focus(); }, 30);
});

// Folder browser (used by the header, settings and the New-project option).
PDC.browse = (opts) => {
  const st = { path: opts.start || '', hidden: false, picked: '' };
  const pathIn = h('input', { type: 'text', class: 'grow mono', spellcheck: false });
  const list = h('div', { class: 'fb-list' });
  const info = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
  let m;
  const go = (path) => {
    PDC.api('/api/fs?path=' + encodeURIComponent(path || '') + '&files=' + (opts.files ? 1 : 0) + '&hidden=' + (st.hidden ? 1 : 0)).then((j) => {
      st.path = j.path; pathIn.value = j.path; st.picked = '';
      clear(list);
      if (j.parent) list.appendChild(item('\u21B0', '..', () => go(j.parent)));
      j.entries.forEach((e) => {
        const full = j.path.replace(/[\\/]$/, '') + (j.path.indexOf('\\') >= 0 && j.path.indexOf('/') < 0 ? '\\' : '/') + e.name;
        if (e.dir) list.appendChild(item('\uD83D\uDCC1', e.name, () => go(full), e.project ? 'project' : ''));
        else list.appendChild(item('\uD83D\uDCC4', e.name, (el) => pick(el, full), ''));
      });
      info.textContent = j.error || (j.truncated ? 'List truncated.' : (j.entries.length + ' entries'));
    });
  };
  const pick = (el, full) => {
    Array.prototype.forEach.call(list.children, (c) => c.classList.remove('sel'));
    el.classList.add('sel'); st.picked = full;
    if (opts.files) { opts.onPick(full); m.close(); }
  };
  const item = (icon, name, fn, tag) => {
    const el = h('div', { class: 'fb-item' }, h('span', { class: 'ico', text: icon }), h('span', { text: name }), tag ? h('span', { class: 'proj', text: tag }) : null);
    el.addEventListener('click', () => fn(el));
    return el;
  };
  pathIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(pathIn.value); });
  const body = h('div', {}, h('div', { class: 'row', style: 'margin-bottom:8px' }, pathIn,
    h('button', { text: 'Go', onclick: () => go(pathIn.value) }),
    h('label', { class: 'chk' }, h('input', { type: 'checkbox', onchange: (e) => { st.hidden = e.target.checked; go(st.path); } }), 'hidden')), list, info);
  const buttons = [{ label: 'Cancel' }];
  if (!opts.files) buttons.push({ label: opts.pickLabel || 'Use this folder', primary: true, onclick: () => opts.onPick(st.path) });
  m = PDC.modal(opts.title || 'Choose', body, buttons);
  go(st.path);
};

// ------------------------------------------------ live permission broker ---
// A gated action (web fetch, pip install, unapproved shell/test command,
// sensitive file read) parks its worker thread server-side and surfaces here
// as `status.pending_permission`. The modal is the only way forward: one of
// the four buttons POSTs /api/permission/decide and the server releases the
// waiting thread (Allow Once / Allow for This Run / Always Allow /
// Deny & Redirect).
const PERM_LABELS = {
  web: 'Web Access', package_install: 'Package Install',
  shell: 'Shell Command', sensitive_file: 'Sensitive File Read',
  external_read: 'External Folder Read', mode_escalation: 'Mode Escalation',
};
let permModal = null, permShownId = '';

PDC.decidePermission = (id, decision) => {
  if (permModal) { const m = permModal; permModal = null; permShownId = ''; m.close(); }
  // A remote/PWA session approves/denies through the remote permission endpoint
  // (read-only mode still permits it); the local GUI uses the loopback route.
  const path = PDC.remote ? '/api/remote/permission' : '/api/permission/decide';
  PDC.api(path, { id: id, decision: decision }).then(() => refreshState());
};

function syncPermissionModal(s) {
  const pp = s.pending_permission || null;
  if (pp && pp.id !== permShownId) {          // a new request: open the modal
    permShownId = pp.id;
    showPermissionModal(pp);
  } else if (!pp && permShownId) {            // answered/timed out: close it
    permShownId = '';
    if (permModal) { const m = permModal; permModal = null; m.close(); }
  }
}

function showPermissionModal(pp) {
  const special = pp.category === 'external_read' ? 'external_read'
    : pp.category === 'mode_escalation' ? 'mode_escalation' : null;
  const label = special
    ? PDC.t('gui.perm.' + special, null, PERM_LABELS[special])
    : (PERM_LABELS[pp.category] || pp.category);
  const body = h('div', { class: 'perm' },
    h('div', { class: 'perm-badge pb-' + pp.category, text: label }),
    h('p', { class: 'perm-sum', text: pp.action_summary || 'The model requests this action.' }),
    pp.reason ? h('p', { class: 'perm-why' }, h('b', { text: 'Why: ' }), pp.reason) : null,
    h('pre', { class: 'perm-detail', text: pp.detail || '(no target shown)' }),
    special
      ? h('p', { class: 'perm-risk', text: PDC.t('gui.perm.' + special + '_hint', null, '') })
      : h('p', { class: 'perm-risk', text: 'Risk: ' + (pp.risk_level || 'medium') +
        ' \u00B7 the run is paused until you decide. Deny & Redirect tells the ' +
        'model to proceed with local project files only.' }));
  const btn = (label, decision, extra) => Object.assign(
    { label: label, stay: true,
      onclick: () => { PDC.decidePermission(pp.id, decision); return false; } },
    extra || {});
  const buttons = [
    btn(PDC.picardText('Allow Once'), 'allow_once', { primary: true, title: PDC.picardTitle('Allow Once') }),
    btn('Allow for This Run', 'allow_run', {}),
    btn('Always Allow', 'allow_always', {}),
  ];
  // Scoped persistence: "Allow '<pattern>' in this project" writes a
  // shell_allowlist_by_project rule, so this command family never asks
  // again here (installs/shells never get a suggestion).
  if (pp.suggested_pattern && pp.project_root) {
    buttons.push(btn(PDC.t('gui.perm.allow_project', { pattern: pp.suggested_pattern },
      "Allow '" + pp.suggested_pattern + "' in this project"), 'allow_project', {}));
  }
  buttons.push(btn('Deny & Redirect', 'deny', { danger: true }));
  permModal = PDC.modal('Permission requested', body, buttons,
    { narrow: true, locked: true, onClose: () => { permModal = null; permShownId = ''; } });
}

// ------------------------------------------------------- markdown to vnodes ---
function inlineNodes(text) {
  const out = [];
  const re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\[[^\]\n]+\]\(https?:\/\/[^)\s]+\))/g;
  let last = 0, m, k = 0;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1]) out.push(html`<code key=${k++}>${m[1].slice(1, -1)}</code>`);
    else if (m[2]) out.push(html`<b key=${k++}>${m[2].slice(2, -2)}</b>`);
    else {
      const mm = /\[([^\]]+)\]\(([^)]+)\)/.exec(m[3]);
      out.push(html`<a key=${k++} href=${mm[2]} target="_blank" rel="noopener noreferrer">${mm[1]}</a>`);
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}
function md(text) {
  const blocks = [];
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0, para = [];
  let list = null;                        // {items: [], ordered}
  const flushPara = () => {
    if (para.length) { blocks.push(html`<p key=${blocks.length}>${inlineNodes(para.join('\n'))}</p>`); para = []; }
  };
  const flushList = () => {
    if (!list) return;
    const items = list.items.map((it, n) => html`<li key=${n}>${inlineNodes(it)}</li>`);
    blocks.push(html`<${list.ordered ? 'ol' : 'ul'} key=${blocks.length}>${items}<//>`);
    list = null;
  };
  while (i < lines.length) {
    const ln = lines[i];
    const fence = /^\s*```\s*([\w+-]*)\s*$/.exec(ln);
    if (fence) {
      flushPara(); flushList();
      const buf = []; i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) { buf.push(lines[i]); i++; }
      i++;
      blocks.push(html`<pre key=${blocks.length}>${fence[1] ? html`<span class="lang">${fence[1]}</span>` : null}<code>${buf.join('\n')}</code></pre>`);
      continue;
    }
    const hd = /^(#{1,4})\s+(.*)$/.exec(ln);
    if (hd) { flushPara(); flushList(); blocks.push(html`<${'h' + hd[1].length} key=${blocks.length}>${inlineNodes(hd[2])}<//>`); i++; continue; }
    const li = /^\s*([-*]|\d+[.)])\s+(.*)$/.exec(ln);
    if (li) {
      flushPara();
      const ordered = /\d/.test(li[1]);
      if (!list || list.ordered !== ordered) { flushList(); list = { items: [], ordered: ordered }; }
      list.items.push(li[2]); i++; continue;
    }
    if (!ln.trim()) { flushPara(); flushList(); i++; continue; }
    flushList(); para.push(ln); i++;
  }
  flushPara(); flushList();
  return blocks;
}
PDC.md = md;

// ------------------------------------------------------------- the store ------
// The composer's draft survives a browser refresh. `pedacito_draft_prompt` is
// written on every input and cleared only when the user submits (or empties)
// the box -- F5 must never cost someone the prompt they just typed.
const DRAFT_KEY = 'pedacito_draft_prompt';
function readDraft() {
  try { return localStorage.getItem(DRAFT_KEY) || ''; } catch (e) { return ''; }
}
function writeDraft(text) {
  try {
    if (text) localStorage.setItem(DRAFT_KEY, text);
    else localStorage.removeItem(DRAFT_KEY);
  } catch (e) {}
}
function clearDraft() { writeDraft(''); }
// The dismissed update version survives reloads, beside the other
// pedacito_* preferences. A strictly newer latest release re-shows the banner;
// the same (or an older cached) latest stays hidden.
const UPDATE_DISMISSED_KEY = 'pedacito_update_dismissed';
function readUpdateDismissed() {
  try { return localStorage.getItem(UPDATE_DISMISSED_KEY) || null; }
  catch (e) { return null; }
}
function writeUpdateDismissed(version) {
  try {
    if (version) localStorage.setItem(UPDATE_DISMISSED_KEY, version);
    else localStorage.removeItem(UPDATE_DISMISSED_KEY);
  } catch (e) {}
}
const REMINDER_DISMISSED_KEY = 'pedacito_update_reminder_dismissed_at';
const REMINDER_TTL_MS = 7 * 24 * 3600 * 1000;
function readReminderDismissedAt() {
  try { return Number(localStorage.getItem(REMINDER_DISMISSED_KEY) || 0) || 0; }
  catch (e) { return 0; }
}
function isReminderDismissed(ts) {
  const t = Number(ts || 0);
  return t > 0 && (Date.now() - t) < REMINDER_TTL_MS;
}
function dismissUpdateReminder() {
  const now = Date.now();
  try { localStorage.setItem(REMINDER_DISMISSED_KEY, String(now)); } catch (e) {}
  if (S && S.ui) S.ui.reminderDismissedAt = now;
  emit();
}
PDC.isReminderDismissed = isReminderDismissed;
PDC.dismissUpdateReminder = dismissUpdateReminder;
const UPDATE_STAGE_RANK = { dev: 0, a: 1, alpha: 1, b: 2, beta: 2,
                            c: 3, rc: 3, pre: 3, preview: 3,
                            post: 5, rev: 5, r: 5 };
function updateVersionKey(text) {
  const m = /^\s*v?(\d+(?:\.\d+)*)(?:[-_.]?(a|alpha|b|beta|c|rc|pre|preview|dev|post|rev|r)[-_.]?(\d*))?/i
    .exec(String(text || ''));
  if (!m) return null;
  const rank = UPDATE_STAGE_RANK[(m[2] || '').toLowerCase()];
  return [m[1].split('.').map(Number),
          rank === undefined ? 4 : rank,
          Number(m[3] || 0)];
}
function isNewerVersion(candidate, base) {
  const a = updateVersionKey(candidate), b = updateVersionKey(base);
  if (!a) return false;
  if (!b) return true;
  const n = Math.max(a[0].length, b[0].length);
  for (let i = 0; i < n; i++) {
    const x = a[0][i] || 0, y = b[0][i] || 0;
    if (x !== y) return x > y;
  }
  return a[1] > b[1] || (a[1] === b[1] && a[2] > b[2]);
}
const savedDraft = readDraft();
const savedUpdateDismissed = readUpdateDismissed();
const savedMode = (() => {
  try { return localStorage.getItem('pedacito_mode') || 'auto-route'; }
  catch (e) { return 'auto-route'; }
})();
const savedCreative = (() => {
  try { return localStorage.getItem('pedacito_creative') === '1'; }
  catch (e) { return false; }
})();

// GUI tabs (WP-5402). The server's default tab never carries the session
// header; every other tab is addressed by `X-Pedacito-Session` / `?session_id=`.
const GUI_DEFAULT_SESSION = 'gui-default';
const SESSION_DRAFTS_KEY = 'pdc_session_drafts';
function readSessionDrafts() {
  try {
    const v = JSON.parse(sessionStorage.getItem(SESSION_DRAFTS_KEY) || '{}');
    return v && typeof v === 'object' && !Array.isArray(v) ? v : {};
  } catch (e) { return {}; }
}
function persistSessionDrafts() {
  try { sessionStorage.setItem(SESSION_DRAFTS_KEY, JSON.stringify(S.sessionDrafts)); } catch (e) {}
}

const S = {
  status: {},
  statusLoaded: false,                    // false until the first /api/state lands
  activeSessionId: GUI_DEFAULT_SESSION,   // the tab this page shows
  guiSessions: [],                        // open tabs: /api/state gui_sessions rows
  sessionDrafts: readSessionDrafts(),     // session id -> unsent composer text
  sessionScroll: {},                      // session id -> transcript scrollTop
  pendingScroll: null,                    // {sid, top}: applied once messages render
  profile_availability: {},               // profile -> available|unavailable|offline|unknown
  memory: null,                           // live RAM/VRAM snapshot (topbar chip + dialog)
  msgs: [], msgTick: 0,                   // msgTick bumps on any message change
  plan: { path: '', exists: false, text: '', tasks: [] },
  review: null, diff: null, diffRel: '', sel: {}, hsel: {}, editing: false,
  editAfterLoad: false,
  ws: { tab: localStorage.getItem('pedacito_ws_tab') || 'files', files: [],
        indexed: [], indexedSet: null, sig: '', filter: '', truncated: false,
        loading: false, backups: [], backupsAt: 0,
        pages: [], page: '', previewRev: 0,
        targets: null, targetsAt: 0, runPage: '', runRev: 0, runCmd: '',
        runCustom: '', runOut: null, runRunning: false },
  cp: { items: [], head_id: '', loaded: false },
  mode: savedMode,
  creative: savedCreative,
  drafts: savedDraft ? { [savedMode]: savedDraft } : {}, attachments: [],
  pinned: [],                              // explicit @file/@symbol picks (session)
  opts: (() => { try { return JSON.parse(localStorage.getItem('pedacito_opts') || '{}'); } catch (e) { return {}; } })(),
  ui: { diffOpen: false, wsCollapsed: false, termFollow: true, optsOpen: false,
        sessionsOpen: false, sessionQuery: '', sessionHits: null, sessionRecent: [],
        reviewTab: 'diff',
        diffMode: localStorage.getItem('pedacito_diff_mode') || 'split',
        view: 'chat', popout: null, popoutAgents: null, folds: {}, planEditing: false, pendingProfile: null,
        refining: false, previousPrompt: null, switchingProfile: false,
        actionBusy: false, planGenerating: false, planGenFrom: null,
        // `@` autocomplete: the open floating menu, its items and the
        // [start,end) text range the chosen insert replaces.
        suggest: null, suggestSeq: 0,
        // Task-vs-Auto suitability: the debounced /api/mode-check verdict for
        // the current Auto draft, the pre-run confirmation bar, and the draft
        // text the user already acknowledged with "Continue with Auto".
        modeCheck: null, modeConfirm: null, autoAck: null,
        // Auto-update notice (pedacito.update): the dismissed version string
        // (a newer release re-shows the banner), the upgrade output drawer,
        // and manual instructions when no upgrade command can be run.
        updateDismissed: savedUpdateDismissed,
        reminderDismissedAt: readReminderDismissedAt(),
        reminderChecking: false,
        updateDrawerOpen: false, updateManual: '', updateRunHidden: false },
  peek: null,
  // Hosted rate-limit pause for the active session (views/chat.js RateLimitCard).
  rateLimit: null,
  how: { query: '', answer: null, loading: false, error: '', useModel: true, draft: '' },
  // Ephemeral ? Help drawer (/how): open flag only. Its answers never join
  // STATE.messages, the SessionStore or the coding thread's KV-cache prefix.
  howDrawer: { open: false },
  // Ephemeral /btw side question: the overlay state only. Never part of the
  // chat transcript, the thread store or the coding prompt.
  btw: { open: false, unread: false, busy: false, query: '', answer: null, error: '' },
  prompt: { report: null, reports: [], diff: null, loading: false,
            error: '', compare: '', runId: '' },
  // Execution Trace Inspector (views/trace.js): run list, the loaded trace,
  // filters and which spans are folded or expanded. `mounted` gates live events.
  trace: { sid: '', run: '', runs: [], data: null, error: '', loading: false,
           q: '', kind: 'all', seq: 0, liveSeq: 0, reloadTimer: 0, mounted: false,
           collapsed: new Set(), open: new Set() },
};
PDC.S = S;

let subs = new Set();
let emitQueued = false;
// Client-side tail cap for the live drawer's reasoning/output buffers.
const MAX_LIVE_DISPLAY = 32768;
function emit() {                         // one repaint per frame, however many events
  if (emitQueued) return;
  emitQueued = true;
  const flush = () => { emitQueued = false; subs.forEach((f) => f()); };
  if (typeof requestAnimationFrame === 'function' && !document.hidden) requestAnimationFrame(flush);
  else setTimeout(flush, 16);
}

const job = () => S.status.job || null;

// Local action state only: a profile switch or another quick header action
// must never look like a running task. `setBusy(false)` is guaranteed in the
// caller's `finally`, so a failed request cannot leave the Run button stuck
// as Stop.
function setBusy(on) {
  S.ui.actionBusy = !!on;
  if (!on) S.ui.switchingProfile = false;
  emit();
}
PDC.setBusy = setBusy;

// One reactive memory store for every consumer (topbar chip, Servers dialog,
// SSE pushes): a fresh snapshot replaces the old one and repaints the page.
PDC.setMemory = (mem) => { if (mem) { S.memory = mem; emit(); } };
PDC.getMemory = () => S.memory;

// ----------------------------------------------------------- ANSI terminal ----
function Term(el) {
  this.el = el; this.lines = []; this.cur = null; this.style = ''; this.fresh = false;
  this.max = 4000; this.raf = 0; this.follow = true; this.frag = null; this.newLine();
}
Term.prototype.newLine = function () {
  if (!this.el) return;
  const div = h('div', { class: 'tl' });
  if (this.frag) this.frag.appendChild(div);
  else this.el.appendChild(div);
  this.cur = div;
  this.lines.push(div);
  if (this.lines.length > this.max) { const old = this.lines.shift(); old.remove(); }
};
Term.prototype.span = function (text) {
  if (!text || !this.el) return;
  if (!this.cur) this.newLine();
  if (!this.cur) return;
  if (this.fresh) { clear(this.cur); this.fresh = false; }
  if (this.style) this.cur.appendChild(h('span', { class: this.style, text: text }));
  else this.cur.appendChild(document.createTextNode(text));
};
Term.prototype.sgr = function (codes) {
  let cls = [];
  if (!codes.length) codes = [0];
  codes.forEach((c) => {
    c = Number(c);
    if (c === 0) cls = [];
    else if (c === 1) cls.push('b');
    else if (c === 2) cls.push('dim');
    else if (c >= 30 && c <= 37) cls.push('c' + c);
    else if (c >= 90 && c <= 97) cls.push('c' + (c - 60));
  });
  this.style = cls.join(' ');
};
Term.prototype.write = function (text) {
  if (!this.el || !text) return;
  // New line rows collect in a fragment and reach the DOM in one append.
  this.frag = document.createDocumentFragment();
  try {
    if (!this.cur) this.newLine();
    const re = /\x1b\[([0-9;?]*)([A-Za-z])|\r\n|\n|\r|\x1b[^[]/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      this.span(text.slice(last, m.index));
      last = m.index + m[0].length;
      if (m[2] === 'm') this.sgr(m[1] ? m[1].split(';') : []);
      else if (m[2] === 'K' || m[2] === 'J') { if (this.cur) clear(this.cur); }
      else if (m[0] === '\n' || m[0] === '\r\n') { this.newLine(); this.fresh = false; }
      else if (m[0] === '\r') this.fresh = true;
    }
    this.span(text.slice(last));
  } finally {
    this.el.appendChild(this.frag);
    this.frag = null;
  }
  this.schedule();
};
Term.prototype.schedule = function () {
  if (this.raf) return;
  this.raf = requestAnimationFrame(() => {
    this.raf = 0;
    if (this.follow && this.el) this.el.scrollTop = this.el.scrollHeight;
  });
};
Term.prototype.reset = function (text) {
  if (!this.el) return;
  if (text && text.length > 65536) text = text.slice(-65536);
  clear(this.el); this.lines = []; this.cur = null; this.style = ''; this.fresh = false; this.newLine();
  if (text) this.write(text);
};
let term = null;
// A snapshot can resolve before WorkspacePane's mount effect has created the
// Term. Keep its terminal text (and any early SSE bytes) until that effect
// runs, otherwise a reload silently drops the recovered terminal.
let pendingTermText = null;
let termBuf = '', termQueued = false;
function termFeed(text) {                 // batch raw SSE terminal traffic
  termBuf += text;
  if (!term || termQueued) return;
  termQueued = true;
  requestAnimationFrame(() => { termQueued = false; if (term && termBuf) { term.write(termBuf); termBuf = ''; } });
}

// ------------------------------------------------------------- run modes ------
// Each mode carries a `title` tooltip and a one-line `hint` under the mode
// selector so Task (one pass) vs Auto (plan + per-item loop) is unmistakable.
const PLAN_HINT = 'Generates or updates PLAN.md without editing code yet.';
// The unified composer (WP-8007): one draft, one mode pill. `api` is the
// POST /api/chat mode the pill sends; `run` is the legacy /api/run mode used
// when a message has no text (attachments only) or for New Project.
const MODES = {
  'auto-route': { label: 'Auto-route', send: 'Send', api: 'auto-route', run: 'task',
    glyph: '\u2726', desc: 'The router picks Ask, Task, Auto or Plan for each message.',
    title: 'Auto-route: the router reads each message and picks read-only Q&A, a single-step Task, a multi-step Auto run or a Plan',
    hint: 'Auto-route picks the right handling for each message. Questions stay read-only; edits need an explicit change request.',
    ph: 'Ask a question or describe a change\u2026' },
  task: { label: 'Task', send: 'Run', api: 'task', run: 'task', glyph: '\u270E',
    desc: 'One single-pass edit for 1\u20133 files or a bug fix.',
    title: 'Task: single-pass edit \u2014 one turn reads and applies your whole prompt',
    hint: 'Single-pass edit \u2014 reads & applies all parts of your prompt together in 1 turn (best for tweaking 1\u20133 files, HTML/CSS, & bug fixes).',
    ph: 'e.g. make the sync client retry three times and update its callers\u2026' },
  explain: { label: 'Ask', send: 'Ask', api: 'ask', run: 'explain', glyph: '?',
    desc: 'Read-only answers about the code. Nothing is written.',
    title: 'Ask: read-only questions about the code \u2014 nothing is written',
    hint: 'Ask how the code works. Read-only \u2014 nothing is written.',
    ph: 'e.g. how does the sync client retry?' },
  auto: { label: 'Auto', send: 'Apply & run', api: 'auto', run: 'auto', glyph: '\u27F3',
    desc: 'Multi-step loop with a PLAN.md checklist and a test check per item.',
    title: 'Auto: autonomous multi-step loop \u2014 PLAN.md checklist, a separate turn + test check per item',
    hint: 'Autonomous multi-step loop \u2014 splits big goals into a PLAN.md checklist and runs a separate turn + test check per item (best for large multi-file features). Tick \u201cPlan only\u201d in Options to review the plan first. By using Auto mode you accept the tool trust boundary: it may write files and run commands in this project.',
    ph: 'e.g. add CSV export to the report page, with tests' },
  plan: { label: 'Plan', send: 'Plan only', api: 'plan', run: 'auto', glyph: '\u2630',
    desc: 'Writes a PLAN.md checklist. No code is changed.',
    title: 'Plan: write a PLAN.md checklist for review \u2014 no files are changed',
    hint: 'Writes a PLAN.md checklist for review. Nothing is applied until you run it as Task or Auto.',
    ph: 'e.g. plan a CSV export for the report page' },
  'new': { label: 'New', send: 'Create', api: 'new', run: 'new', glyph: '+',
    title: 'New: scaffold a brand-new project in a target directory',
    hint: 'Scaffolds a brand-new project in a target directory.',
    ph: 'e.g. a CLI todo manager with sqlite storage and a --json flag' },
  // Legacy How mode: kept only so a saved pedacito_mode = "how" still loads.
  // It is hidden from the pill menu (MODE_ORDER) and opens the Help drawer.
  how: { label: 'Help', send: 'Ask', api: 'ask', run: 'explain', glyph: '?',
    desc: 'Help about pedacito itself: CLI commands, GUI features, settings.',
    title: 'How: help about pedacito itself \u2014 CLI commands, GUI features, settings',
    hint: 'Ask how to do anything in the CLI or where a setting/feature lives in the GUI. Answers stay out of your coding thread.',
    ph: 'e.g. how do I disable thinking?' }
};
const MODE_ORDER = ['auto-route', 'explain', 'task', 'auto', 'plan'];
const HOW_TOPICS = [
  ['Switch or import models', 'How do I switch models or import a new model?'],
  ['Tune settings for small models', 'How do I tune settings for small models?'],
  ['Toggle reasoning / thinking', 'How do I disable model thinking or reasoning?'],
  ['CLI vs GUI cheat sheet', 'Show me a CLI vs GUI cheat sheet'],
  ['Undo / restore backups', 'How do I undo an Auto or Edit run and restore a backup?'],
  ['Reset config to baseline', 'How do I reset my settings or config to the baseline?'],
  ['Reference a file in chat', 'How do I reference a file in chat?'],
  ['Creative / design mode', 'How do I turn on creative mode for design tasks?']
];
const OPTS = {
  task: [
    { k: 'write', label: 'Writing', type: 'select', def: 'review', opts: [['review', 'Review before writing'], ['apply', 'Write directly (backup first)']] },
    { k: 'plan', label: 'Planning', type: 'select', def: 'auto', opts: [['auto', 'Automatic'], ['always', 'Always plan'], ['never', 'Never']], note: 'Planning runs only with direct writes.' },
    { k: 'steps', label: 'Max lookups (0 = config)', type: 'number', def: '' },
    { k: 'reindex', label: 'Refresh index first', type: 'check', def: false },
    { k: 'hybrid', label: 'Hybrid Architect (a strong model plans, the editor implements)', type: 'check', def: false, span2: true },
    { k: 'architect_provider', label: 'Architect profile (Stage 1 planner)', type: 'select', def: '', opts: [], span2: true }
  ],
  explain: [],
  auto: [
    { k: 'plan_only', label: 'Plan only (write the checklist, change no files)', type: 'check', def: false, span2: true },
    { k: 'plan_file', label: 'Use an existing plan file', type: 'text', browse: 'file', span2: true, ph: 'optional (default PLAN.md)' },
    { k: 'verify', label: 'Verify command after each task', type: 'text', span2: true, ph: 'e.g. pytest -q' },
    { k: 'repair', label: 'Repair rounds', type: 'number', def: '' },
    { k: 'max_tasks', label: 'Max tasks (0 = no cap)', type: 'number', def: '' },
    { k: 'max_minutes', label: 'Max minutes (0 = no cap)', type: 'number', def: '' },
    { k: 'worktree', label: 'Git worktree name', type: 'text', ph: 'optional' },
    { k: 'keep_going', label: 'Keep going after a failed task', type: 'check', def: false },
    { k: 'auto_install', label: 'Pip-install missing modules', type: 'check', def: false },
    { k: 'diagnostics', label: 'Run linter/type checker', type: 'check', def: false },
    { k: 'force', label: 'Always start a new plan', type: 'check', def: false }
  ],
  'new': [
    { k: 'project', label: 'New project folder', type: 'text', browse: 'dir', span2: true, ph: '/path/to/new-project' },
    { k: 'build', label: 'What to do', type: 'select', def: 'build', opts: [['build', 'Build it'], ['preview', 'Preview the plan (writes nothing)'], ['review', 'Build, then review'], ['plan', 'Header skeleton only']], span2: true },
    { k: 'complex', label: 'Complex: hand it to the autonomous loop', type: 'check', def: false, span2: true },
    { k: 'verify', label: 'Verify command', type: 'text', span2: true, ph: 'e.g. python -m pytest -q' },
    { k: 'repair', label: 'Repair rounds', type: 'number', def: '' },
    { k: 'max_tasks', label: 'Max tasks', type: 'number', def: '' },
    { k: 'max_minutes', label: 'Max minutes', type: 'number', def: '' },
    { k: 'force', label: 'Allow a non-empty folder', type: 'check', def: false },
    { k: 'keep_going', label: 'Keep going after a failure', type: 'check', def: false },
    { k: 'auto_install', label: 'Pip-install missing modules', type: 'check', def: false }
  ],
  'auto-route': []
};
// Plan writes the checklist only, so it offers the Auto options minus the
// "Plan only" tick (Plan is always plan-only).
OPTS.plan = OPTS.auto.filter((o) => o.k !== 'plan_only');
OPTS.how = [];
if (!MODES[S.mode]) S.mode = 'auto-route';
if (S.mode === 'how') S.howDrawer.open = true;
function opt(mode, k) {
  const o = (S.opts[mode] = S.opts[mode] || {});
  if (!(k in o)) {
    const d = OPTS[mode].filter((x) => x.k === k)[0];
    o[k] = d ? d.def : '';
  }
  return o[k];
}
function saveOpts() { try { localStorage.setItem('pedacito_opts', JSON.stringify(S.opts)); } catch (e) {} }

// --------------------------------------------------------------- actions ------
let lastErr = '', lastReviewKey = '', lastJobId = 0, lastFilesSig = '';
let lastNewRoot = null;                 // last completed New project adopted

// One /api/state request at a time: calls that arrive mid-flight coalesce into
// a single follow-up. While the event stream is live and the transcript is
// loaded, the poll asks for `?lite=1` (no transcript, capped live buffers).
let refreshInFlight = null, refreshPending = false, refreshNeedFull = false;
let sessionEpoch = 0;                       // bumps on every tab switch: stale replies are dropped
function refreshState(opts) {
  if (opts && opts.full) refreshNeedFull = true;
  if (refreshInFlight) { refreshPending = true; return refreshInFlight; }
  const lite = !refreshNeedFull && !!es && es.readyState === 1 && S.msgs.length > 0;
  refreshNeedFull = false;
  const epoch = sessionEpoch;
  refreshInFlight = PDC.api(lite ? '/api/state?lite=1' : '/api/state')
    .then((s) => {
      if (epoch !== sessionEpoch) return;
      if (s && s._status === 404 && S.activeSessionId !== GUI_DEFAULT_SESSION) {
        // The tab was closed elsewhere: fall back to the default tab.
        PDC.toast('That tab was closed.', true);
        switchGuiSession(GUI_DEFAULT_SESSION, { keep: false });
        return;
      }
      applyStatus(s);
    }, () => {})
    .finally(() => {
      refreshInFlight = null;
      if (refreshPending) { refreshPending = false; refreshState(); }
    });
  return refreshInFlight;
}
PDC.refreshState = refreshState;

// A New job finished: the server already adopted the project it created
// (active root, index, session log carrying the creation turn). Follow it
// without a manual browser refresh -- sync the path box, drop the mode
// selector back to Task so follow-up edits are one keystroke away, and
// resync transcript, file tree, index status and sessions from /api/state.
function adoptNewProject(root) {
  if (!root) return;
  lastNewRoot = root;
  const el = document.getElementById('path');
  if (el && document.activeElement !== el) el.value = root;
  if (S.mode === 'new') {
    S.mode = 'task';
    try { localStorage.setItem('pedacito_mode', 'task'); } catch (e) {}
  }
  S.ui.optsOpen = false;
  emit();
  refreshState();
  setTimeout(() => { const ta = $('input'); if (ta) ta.focus(); }, 30);
}

function applyStatus(s) {
  const prev = S.status;
  S.status = s;
  S.statusLoaded = true;
  if (PDC.syncSettingsFromState) PDC.syncSettingsFromState(s);
  if (Array.isArray(s.gui_sessions)) S.guiSessions = s.gui_sessions;
  if (prev && prev.root !== s.root && S.pinned.length) S.pinned = [];
  syncPermissionModal(s);               // live permission requests open the modal
  if (prev.active_thread_id && s.active_thread_id && s.active_thread_id !== prev.active_thread_id) {
    S.msgs = [];                       // a different conversation: the ids
    S.msgTick++;                       // restart, so merging would mix threads
  }
  if (Array.isArray(s.messages)) reconcileMessages(s.messages);
  else if (typeof s.messages_count === 'number'
      && (s.messages_count > S.msgs.length || (s.messages_count === 0 && S.msgs.length))) {
    refreshState({ full: true });         // a lite poll saw rows we lack: one full sync
  }
  if (s.error && s.error !== lastErr && !s.job) PDC.toast(s.error.split('\n')[0], true);
  lastErr = s.error || '';
  const rkey = s.review ? s.review.id + ':' + s.review.outcome : '';
  if (rkey !== lastReviewKey) { lastReviewKey = rkey; loadReview(); }
  const j = s.job;
  if (S.rateLimit && j && j.id !== S.rateLimit.jobId) S.rateLimit = null;  // a new run: the pause resolved
  // Fallback for a missed SSE job-end: the status carries the last completed
  // New project's root. The first sighting only records it -- a page reload
  // must not yank a mode the user deliberately picked after that build.
  if (s.new_project_root && s.new_project_root !== lastNewRoot) {
    if (lastNewRoot === null) lastNewRoot = s.new_project_root;
    else if (!j) adoptNewProject(s.new_project_root);
  }
  // The plan file is written/ticks WHILE Auto or a planned Task runs. Use the
  // live payload carried by /api/state every poll (and fall back to /api/plan
  // for an older server), so PLAN.md appears as soon as the planner writes it
  // and each [x] lands immediately -- not when the whole run finishes.
  if (s.plan) applyPlanPayload(s.plan);
  else if (j && (j.kind === 'auto' || j.kind === 'task')) loadPlan();
  if (j && j.id !== lastJobId) loadPlan();
  if (!j && lastJobId) {
    collapseDone(); loadPlan(); loadReview(); loadFiles(); loadBackups();
    loadPreview(true); loadRunnerTargets(true); loadCheckpoints(true);
    if (S.ws.tab === 'prompt') loadPromptReport(true);
  }
  if (!j && S.ui.planGenerating && !S.ui.planGenFrom) {
    S.ui.planGenerating = false;
    S.ui.planGenFrom = null;
  }
  if (!j && S.ui.planGenerating && lastJobId) {
    // The planner/run ended without writing a replacement: stop claiming a
    // new plan is coming and show whatever is on disk.
    S.ui.planGenerating = false;
    S.ui.planGenFrom = null;
  }
  lastJobId = j ? j.id : 0;
  if ((s.root || '') !== (prev.root || '')) {
    loadPreview();                              // project opened/switched
    S.ws.targets = null; S.ws.runOut = null;
    S.prompt.report = null; S.prompt.reports = []; S.prompt.diff = null;
    S.prompt.error = ''; S.prompt.compare = ''; S.prompt.runId = '';
    loadRunnerTargets(true);
    S.cp.loaded = false;
    loadCheckpoints(true);
    if (S.ws.tab === 'prompt' && s.root) loadPromptReport(true);
  }
  if ((s.files_sig || '') !== lastFilesSig) {   // index or workspace changed
    lastFilesSig = s.files_sig || '';
    if (S.ws.tab === 'files' && s.root) loadFiles();
    // Live Preview stays live WHILE a run writes: re-list pages and reload
    // the framed page whenever the workspace signature moves.
    if (S.ws.tab === 'preview' && s.root) loadPreview(true);
    if (S.ws.tab === 'runner' && s.root) { loadRunnerTargets(true); S.ws.runRev++; emit(); }
  }
  if (S.ui.pendingProfile !== null && s.profile === S.ui.pendingProfile) S.ui.pendingProfile = null;
  // Colorscheme: config.toml (gui_theme) is the source of truth. On the
  // first poll the server wins only over an untouched browser (a browser-
  // local pick that could not be persisted \u2014 no user config file \u2014 must
  // not be erased on every reload). Afterwards a changed server value is a
  // real Settings/config edit: follow it even while an engine palette is
  // active, so the edit repaints (applyTheme clears the engine tokens). A
  // browser-local pick that could not be persisted leaves the server value
  // unchanged, so it is never overwritten here.
  if (typeof s.gui_theme === 'string' && s.gui_theme && s.gui_theme !== lastServerTheme) {
    let local = 'slate';
    try { local = localStorage.getItem('pedacito_theme') || 'slate'; } catch (err) {}
    const follow = lastServerTheme === null ? local === 'slate' : true;
    if (follow) applyTheme(s.gui_theme, false);
    lastServerTheme = s.gui_theme;
    if (s.gui_high_contrast === true) loadActiveTheme();   // applyTheme cleared the overlay
  }
  if (s.gui_high_contrast !== lastServerHighContrast) {
    lastServerHighContrast = s.gui_high_contrast;
    loadActiveTheme();
  }
  if (s.needs_setup && !sessionStorage.getItem('pedacito_setup_shown')) {
    sessionStorage.setItem('pedacito_setup_shown', '1');
    callSettings();
  }
  emit();
}

function collapseDone() {
  S.msgs.forEach((m) => {
    if ((m.role === 'stream' || m.role === 'activity') && m.job && !jobActive(m.job)) m.uiOpen = false;
  });
  S.msgTick++;
}
function jobActive(id) { return !!(job() && job().id === id); }

// Live "Thinking & Stream" drawer: while a Task/Auto/New/Refine job runs, the
// throttled `llm_stream` SSE deltas are folded into job.live_reasoning and
// job.live_content. The drawer shows the active phase, token count and speed,
// with two auto-scrolling panes for the reasoning block and the raw output.
function LiveStreamDrawer() {
  const j = job();
  const [open, setOpen] = useState(true);
  const [tab, setTab] = useState('reasoning');
  const paneRef = useRef(null);
  const scrollRafRef = useRef(0);
  const reasoning = (j && j.live_reasoning) || '';
  const content = (j && j.live_content) || '';
  const text = tab === 'reasoning' ? reasoning : content;
  useEffect(() => {
    if (!open || scrollRafRef.current) return;
    scrollRafRef.current = requestAnimationFrame(() => {
      scrollRafRef.current = 0;
      const el = paneRef.current;
      if (el) el.scrollTop = el.scrollHeight;
    });
  }, [text, tab, open, j && j.id]);
  useEffect(() => () => {
    if (scrollRafRef.current) cancelAnimationFrame(scrollRafRef.current);
    scrollRafRef.current = 0;
  }, []);
  if (!j) return null;
  const phase = j.stream_phase || '';
  const stopped = !!j.cancelled;
  const label = stopped ? 'Stopped by user'
    : phase === 'reasoning' ? 'Thinking...'
    : phase === 'content' ? 'Writing code...'
    : 'Waiting for the model...';
  const tokens = Number(j.live_tokens || 0);
  const speed = Number(j.live_tok_per_sec || 0);
  return html`
    <div class=${'live-drawer' + (open ? ' open' : '') + (stopped ? ' stopped' : '')}
         id="liveStreamDrawer">
      <div class="live-head">
        <button class="live-toggle" title=${open ? 'collapse live stream' : 'expand live stream'}
                onClick=${() => setOpen(!open)}>${open ? '\u25BE' : '\u25B8'}</button>
        <span class=${'live-phase ' + (stopped ? 'stopped' : phase || 'waiting')}>
          <i class="live-dot"></i>${label}</span>
        <span class="live-stat"><b>${PDC.fmtInt(tokens)}</b> tok</span>
        <span class="live-stat"><b>${speed.toFixed(1)}</b> tok/s</span>
        <span class="grow"></span>
        ${stopped ? null : html`<button class="ghost small live-stop"
          onClick=${() => stop()}>Stop</button>`}
      </div>
      ${open ? html`
        <div class="live-tabs">
          <button class=${'live-tab' + (tab === 'reasoning' ? ' on' : '')}
                  onClick=${() => setTab('reasoning')}>Reasoning ${'<think>'}</button>
          <button class=${'live-tab' + (tab === 'content' ? ' on' : '')}
                  onClick=${() => setTab('content')}>Live Output</button>
          <span class="muted small-text grow">${stopped ? 'Stopped by user' : 'auto-scrolling'}</span>
        </div>
        <pre class=${'live-pane ' + (tab === 'reasoning' ? 'reason-text' : 'output-text')}
             ref=${paneRef}>${text || (tab === 'reasoning'
               ? 'No reasoning yet. Models that expose hidden thinking stream it here.'
               : 'Output starts as the model writes.')}</pre>` : null}
    </div>`;
}

// ---- snapshot + SSE stream ----
let es = null;
function addMsg(m) {
  if (!m || m.id == null) return;
  const i = S.msgs.findIndex((x) => x.id === m.id);
  if (i >= 0) {                           // already reconciled from state
    const prev = S.msgs[i];
    const merged = { ...prev, ...m, rev: (prev.rev || 0) + 1 };
    if (m.role === 'stream' && prev.role !== 'stream') {
      merged.role = prev.role;            // don't undo a final promotion
      merged.text = prev.text;
    }
    S.msgs = S.msgs.slice();
    S.msgs[i] = merged;
  } else {
    m.rev = 0;
    if (m.role === 'stream' || m.role === 'activity') m.uiOpen = jobActive(m.job);
    S.msgs = S.msgs.concat([m]);
  }
  S.msgTick++;
}

// Fold /api/state's transcript into the live one. The server list is
// authoritative, but the response can predate an SSE event already applied in
// the page; keep those newer messages (id greater than the newest server id)
// instead of dropping them. Existing messages keep their UI state (open/closed
// folds, rendered markdown) and only re-render when their text or role changed.
function reconcileMessages(incoming) {
  if (!Array.isArray(incoming)) return;
  if (!incoming.length) {                  // an explicitly cleared transcript
    if (S.msgs.length) { S.msgs = []; S.msgTick++; }
    return;
  }
  const old = new Map(S.msgs.map((m) => [m.id, m]));
  const seen = new Set();
  let changed = incoming.length !== S.msgs.length;
  const merged = incoming.map((m) => {
    seen.add(m.id);
    const prev = old.get(m.id);
    if (!prev) { changed = true; return { ...m, rev: 0 }; }
    // A poll response can predate the msg_set that promoted a stream to the
    // final assistant answer; never let that stale copy fold it back.
    const staleStream = m.role === 'stream' && prev.role !== 'stream';
    let text = staleStream ? (prev.text || '')
      : (typeof m.text === 'string' ? m.text : (prev.text || ''));
    // Never replace a longer live stream with an older, shorter snapshot.
    if (m.role === 'stream' && prev.role === 'stream'
        && (prev.text || '').length > text.length) text = prev.text;
    const role = staleStream ? prev.role : (m.role || prev.role);
    const dirty = text !== prev.text || role !== prev.role
      || Object.keys(m).some((k) => k !== 'text' && k !== 'role'
        && k !== 'rev' && k !== 'uiOpen'
        && JSON.stringify(m[k]) !== JSON.stringify(prev[k]));
    if (dirty) changed = true;
    return { ...prev, ...m, text, role, rev: (prev.rev || 0) + (dirty ? 1 : 0) };
  });
  const newest = incoming.length ? incoming[incoming.length - 1].id : 0;
  S.msgs.forEach((m) => {
    if (!seen.has(m.id) && m.id > newest) { merged.push(m); changed = true; }
  });
  if (!changed) return;
  merged.sort((a, b) => a.id - b.id);
  S.msgs = merged;
  S.msgTick++;
}
function loadSnapshot() {
  const epoch = sessionEpoch;
  return PDC.api('/api/snapshot').then((snap) => {
    if (snap._status !== 200 || epoch !== sessionEpoch) return;
    S.msgs = (snap.messages || []).map((m) => ({ ...m, rev: 0 }));
    S.msgTick++;
    const status = snap.status || {};
    lastJobId = status.job ? status.job.id : 0;
    lastReviewKey = status.review ? status.review.id + ':' + status.review.outcome : '';
    lastFilesSig = status.files_sig || '';
    applyStatus(status);
    if (term) term.reset(snap.term || '');
    else pendingTermText = snap.term || '';
    connect(snap.seq || 0);
    loadReview();
    loadPlan();
    if (S.status.root && S.ws.tab === 'files') loadFiles(true);
    loadPreview();
    emit();
  });
}
// The live event stream of the tab on screen (the default tab keeps the bare URL).
function eventsUrl(seq) {
  const sid = S.activeSessionId && S.activeSessionId !== GUI_DEFAULT_SESSION
    ? 'session_id=' + encodeURIComponent(S.activeSessionId) + '&' : '';
  return '/events?' + sid + 'since=' + seq;
}
function connect(seq) {
  if (es) { es.close(); es = null; }
  const stream = new EventSource(eventsUrl(seq));
  es = stream;
  const on = (type, fn) => stream.addEventListener(type, (e) => fn(JSON.parse(e.data)));
  on('msg_new', (e) => { addMsg(e.msg); emit(); });
  on('msg_append', (e) => {
    const m = S.msgs.find((x) => x.id === e.id);
    if (!m) { refreshState(); return; }   // fell out of the local view
    m.text += e.text; m.rev = (m.rev || 0) + 1; S.msgTick++;
    emit();
  });
  on('msg_set', (e) => {
    const i = S.msgs.findIndex((x) => x.id === e.id);
    if (i < 0) { refreshState(); return; }
    const prev = S.msgs[i];
    const fields = { ...e.fields };
    if (prev.role === 'assistant' && fields.role === 'stream') {
      delete fields.role;                 // never undo a final promotion
    }
    S.msgs = S.msgs.slice();
    S.msgs[i] = { ...prev, ...fields, rev: (prev.rev || 0) + 1 };
    S.msgTick++; emit();
  });
  on('msgs_clear', () => { S.msgs = []; S.msgTick++; emit(); });
  on('term', (e) => termFeed(e.text));
  on('term_clear', () => { if (term) term.reset(''); });
  on('usage', () => refreshState());
  // Live RAM/VRAM pushed after evictions and finished jobs: the topbar chip
  // follows model switches without waiting for its next poll.
  on('hardware', (ev) => PDC.setMemory(ev.memory));
  on('stream', (e) => {
    // Live token deltas from the model. Append locally so the drawer moves
    // several times a second without a /api/state round trip; the poll
    // snapshot remains authoritative after a reconnect.
    const j = S.status.job;
    if (!j || (e && e.job != null && e.job !== j.id)) return;
    if (e.delta_reasoning) j.live_reasoning = ((j.live_reasoning || '') + e.delta_reasoning).slice(-MAX_LIVE_DISPLAY);
    if (e.delta_content) j.live_content = ((j.live_content || '') + e.delta_content).slice(-MAX_LIVE_DISPLAY);
    if (e.phase) j.stream_phase = e.phase;
    if (e.tokens != null) j.live_tokens = e.tokens;
    if (e.tok_per_sec != null) j.live_tok_per_sec = e.tok_per_sec;
    emit();
  });
  on('security', (e) => {
    if (e && e.message) PDC.toast(e.message);
    refreshState();
  });
  // WP-4202B: run finished / failed / permission / budget (redacted server-side).
  on('notify', (e) => {
    if (!e || !e.title) return;
    PDC.toast(e.body ? e.title + ' \u2014 ' + e.body : e.title,
      e.event === 'failed' || e.event === 'budget');
  });
  on('interleaved', (e) => {
    // Live tool-call cards from the interleaved engine. Append locally so
    // the Activity pane moves without a /api/state round trip; the poll
    // snapshot remains authoritative after a reconnect.
    const eng = S.status && S.status.engine;
    if (eng && e && e.kind) {
      eng.interleaved = (eng.interleaved || []).concat([e]).slice(-120);
      emit();
    }
  });
  // Auto-update: the check's notice and the upgrade run's start/end resync
  // state; per-line subprocess output appends locally (like 'stream' does).
  on('update', () => refreshState());
  on('update_run', (e) => {
    if (e && e.running) S.ui.updateRunHidden = false;  // a new run re-shows it
    refreshState();
  });
  on('update_output', (e) => {
    const r = S.status.update_run;
    if (r && e && typeof e.line === 'string') {
      r.output = ((r.output || '') + e.line + '\n').slice(-100000);
      emit();
    }
  });
  on('job', (e) => {
    // A finished New job carries the project it created: adopt the workspace
    // (path box, Task mode, session view) right here, then resync everything.
    // The end event fires once per job, so even rebuilding the SAME folder
    // drops the mode back to Task; lastNewRoot only dedupes the poll fallback.
    if (e.state === 'end' && e.kind === 'new' && e.project_root) adoptNewProject(e.project_root);
    refreshState();
  });
  on('permission', () => refreshState());         // a gated action is waiting
  on('permission_decided', () => refreshState()); // someone answered it
  on('queue_updated', () => refreshState());      // a queued prompt was added/edited/removed
  // PLAN.md was created or a box was ticked: refresh the checklist now.
  on('plan', () => loadPlan());
  // Execution Trace Inspector: step/call/fold/verify/gate events extend the open
  // hierarchy in place; the view is lazy, so these are no-ops until it loads.
  ['step', 'call', 'fold', 'verify', 'gate_error', 'rate_limit_pause', 'finish'].forEach((t) => on(t, (e) => {
    if (PDC.traceEvent) PDC.traceEvent(t, e);
  }));
  // Hosted rate limit: jobs.py emits rate_limit_pause (provider, reset_at,
  // retry_after_s, auto_resume) when the run parks; rate_limit_resume clears it.
  on('rate_limit_pause', (e) => {
    const resetAt = Number(e.reset_at) || (Date.now() / 1000 + Number(e.retry_after_s || 0));
    S.rateLimit = { provider: String(e.provider || ''), reset_at: resetAt,
      auto_resume: !!e.auto_resume, jobId: S.status && S.status.job ? S.status.job.id : 0 };
    emit();
  });
  on('rate_limit_resume', () => { S.rateLimit = null; emit(); });
  ['status', 'review', 'review_done'].forEach((t) => on(t, () => refreshState()));
  stream.addEventListener('resync', () => { stream.close(); es = null; loadSnapshot(); });
}

// ---- GUI tabs: switch, open, close, sidebar (WP-5402) ----
function switchGuiSession(sid, opts) {
  const next = String(sid || GUI_DEFAULT_SESSION);
  const prev = S.activeSessionId || GUI_DEFAULT_SESSION;
  if (next === prev) return;
  if (!opts || opts.keep !== false) {
    const msgs = $('messages');
    S.sessionDrafts[prev] = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
    S.sessionScroll[prev] = msgs ? msgs.scrollTop : 0;
    persistSessionDrafts();
  }
  if (es) { es.close(); es = null; }
  sessionEpoch++;
  S.activeSessionId = next;
  S.msgs = []; S.msgTick++;
  S.rateLimit = null;
  S.pendingScroll = { sid: next, top: S.sessionScroll[next] || 0 };
  connect(0);
  refreshState({ full: true });
  loadPlan();
  loadReview();
  requestAnimationFrame(() => {
    if (S.activeSessionId !== next) return;
    const draft = S.sessionDrafts[next] || '';
    S.drafts[S.mode] = draft;
    if (inputEl) inputEl.value = draft;
    writeDraft(draft);
    emit();
  });
  emit();
}

function newGuiSession() {
  PDC.api('/api/gui/sessions/new', {}).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not open a new tab.', true); return; }
    S.guiSessions = j.sessions || S.guiSessions;
    switchGuiSession(j.session_id);
  });
}

function closeGuiSession(sid) {
  if (!sid || sid === GUI_DEFAULT_SESSION) return;
  if (sid === S.activeSessionId) switchGuiSession(GUI_DEFAULT_SESSION, { keep: false });
  PDC.api('/api/gui/sessions/close', { session_id: sid }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not close that tab.', true); return; }
    S.guiSessions = j.sessions || S.guiSessions;
    delete S.sessionDrafts[sid];
    delete S.sessionScroll[sid];
    persistSessionDrafts();
    emit();
  });
}

function loadRecentSessions() {
  PDC.api('/api/sessions').then((j) => {
    if (!j.ok) return;
    S.ui.sessionRecent = j.sessions || [];
    emit();
  });
}

let sessionSearchTimer = 0;
function runSessionSearch() {
  const text = (S.ui.sessionQuery || '').trim();
  if (!text) { S.ui.sessionHits = null; emit(); return; }
  PDC.api('/api/sessions/search?q=' + encodeURIComponent(text) + '&scope=repo&archived=0').then((j) => {
    if ((S.ui.sessionQuery || '').trim() !== text) return;   // a newer query is in flight
    const seen = new Set();
    S.ui.sessionHits = j.ok ? (j.hits || []).filter((hit) => {
      if (seen.has(hit.session_id)) return false;
      seen.add(hit.session_id);
      return true;
    }) : [];
    emit();
  });
}

function setSessionQuery(q) {
  S.ui.sessionQuery = q;
  clearTimeout(sessionSearchTimer);
  sessionSearchTimer = setTimeout(runSessionSearch, 220);
  emit();
}

function toggleSessionsSidebar() {
  S.ui.sessionsOpen = !S.ui.sessionsOpen;
  if (S.ui.sessionsOpen) loadRecentSessions();
  emit();
}

function sessionAction(kind, row) {
  let body;
  if (kind === 'pin') body = { pinned: !row.pinned };
  else if (kind === 'archive') body = { archived: !row.archived };
  else {
    const title = window.prompt(PDC.t('gui.session.rename_prompt', null, 'Rename session'), row.title || '');
    if (!title || !title.trim()) return;
    body = { title: title.trim() };
  }
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/' + kind, body).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not update that session.', true); return; }
    loadRecentSessions();
    runSessionSearch();
  });
}

const ATTN_LABELS = { running: 'running', waiting_permission: 'perm', done: 'done', failed: 'failed' };
function attentionBadge(state) {
  const label = ATTN_LABELS[state];
  return label ? html`<span class=${'attn attn-' + state} title=${state}>${label}</span>` : null;
}

function scrollSessionTabs(dir) {
  const track = $('sessionTabs');
  if (track) track.scrollBy({ left: dir * 180, behavior: 'smooth' });
}

function SessionTabBar() {
  const open = !!S.ui.sessionsOpen;
  const rows = S.guiSessions.length ? S.guiSessions : [{
    session_id: GUI_DEFAULT_SESSION,
    title: PDC.t('gui.session.main', null, 'Main'),
    attention_state: S.status.attention_state || 'idle',
  }];
  return html`
    <div id="sessionArea">
      <div class="session-bar" id="sessionBar" role="tablist">
        <button class="sess-scroll" id="sessScrollL" title="scroll tabs left"
                aria-label="scroll tabs left" onClick=${() => scrollSessionTabs(-1)}>\u2039</button>
        <div class="session-tabs" id="sessionTabs">
          ${rows.map((row) => {
            const on = row.session_id === S.activeSessionId;
            return html`
              <div key=${row.session_id} class=${'sess-tab' + (on ? ' on' : '')}>
                <button class="sess-tab-main" role="tab" aria-selected=${on ? 'true' : 'false'}
                        title=${row.root || row.title}
                        onClick=${() => switchGuiSession(row.session_id)}>
                  ${attentionBadge(row.attention_state)}
                  <span class="sess-tab-title">${row.title || row.session_id}</span>
                </button>
                ${row.session_id !== GUI_DEFAULT_SESSION ? html`
                  <button class="sess-tab-close" title=${PDC.t('gui.session.close', null, 'Close tab')}
                          aria-label=${PDC.t('gui.session.close', null, 'Close tab')}
                          onClick=${() => closeGuiSession(row.session_id)}>\u00d7</button>` : null}
              </div>`;
          })}
        </div>
        <button class="sess-scroll" id="sessScrollR" title="scroll tabs right"
                aria-label="scroll tabs right" onClick=${() => scrollSessionTabs(1)}>\u203a</button>
        <button class="ghost small" id="newGuiSession"
                title=${PDC.t('gui.session.new_title', null, 'open a new tab on this project')}
                onClick=${newGuiSession}>+ ${PDC.t('gui.session.new', null, 'New Tab')}</button>
        <button class="ghost small" id="sessionsToggle" aria-expanded=${open ? 'true' : 'false'}
                onClick=${toggleSessionsSidebar}>${open ? '\u25BE' : '\u25B8'} ${PDC.t('gui.session.sidebar', null, 'Sessions')}</button>
      </div>
      ${open ? html`<${SessionsSidebar} />` : null}
    </div>`;
}

function SessionsSidebar() {
  const query = S.ui.sessionQuery || '';
  const searching = !!query.trim();
  const rows = searching ? (S.ui.sessionHits || []) : (S.ui.sessionRecent || []);
  return html`
    <div class="sess-side" id="sessionSide">
      <input type="search" class="sess-search" id="sessionSearch" value=${query}
             placeholder=${PDC.t('gui.session.search', null, 'Search saved sessions')}
             oninput=${(e) => setSessionQuery(e.target.value)} />
      <div class="sess-list">
        ${!rows.length ? html`<div class="muted small-text">${searching
          ? PDC.t('gui.session.no_hits', null, 'No matching sessions.')
          : PDC.t('gui.session.none', null, 'No saved sessions yet.')}</div>` : null}
        ${rows.map((row) => html`
          <div key=${row.session_id} class=${'sess-row' + (row.archived ? ' archived' : '')}>
            <div class="sess-row-main">
              <div class="sess-row-title">
                ${row.pinned ? html`<span class="sess-pill">pinned</span>` : null}
                <span class="sess-row-name">${row.title || row.session_id}</span>
                ${row.git_branch ? html`<span class="sess-pill">${row.git_branch}</span>` : null}
              </div>
              ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
            </div>
            <div class="sess-row-actions">
              <button class="ghost small" onClick=${() => sessionAction('pin', row)}>${row.pinned ? 'Unpin' : 'Pin'}</button>
              <button class="ghost small" onClick=${() => sessionAction('rename', row)}>Rename</button>
              <button class="ghost small" onClick=${() => sessionAction('archive', row)}>${row.archived ? 'Unarchive' : 'Archive'}</button>
            </div>
          </div>`)}
      </div>
    </div>`;
}

// ---- project ----
function openProject(path, profile) {
  if (!path) { PDC.toast('Enter a project folder (or use Browse).', true); return; }
  PDC.api('/api/project', { path: path, profile: profile || '' }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'busy', true);
    refreshState();
  });
}
let peekTimer = 0, peeked = '';
function peek(path) {                     // list profiles of a folder not yet
  clearTimeout(peekTimer);                // opened (header only; no state change)
  peekTimer = setTimeout(() => {
    if (!path || path === peeked || path === S.status.root) return;
    PDC.api('/api/peek', { path: path }).then((j) => {
      if (!j.ok) return;
      peeked = path;
      S.peek = j;
      emit();
    });
  }, 450);
}
async function switchProfile(name) {
  S.ui.pendingProfile = name;
  S.ui.switchingProfile = true;
  emit();
  try {
    const j = await PDC.api('/api/profile', { profile: name });
    if (!j.ok) {
      S.ui.pendingProfile = null;
      PDC.toast(j.detail || 'could not switch profile', true);
    } else PDC.toast('Profile: ' + (name || 'default'));
  } catch (e) {
    S.ui.pendingProfile = null;
    PDC.toast('Could not switch profile.', true);
  } finally {
    // /api/profile is synchronous and never claims the job slot. Make that
    // visible here too: no loading state may survive a profile switch.
    setBusy(false);
    S.ui.switchingProfile = false;
    await refreshState();
    emit();
  }
}
function startNewProject() {
  // One shared draft: the description typed in the composer follows into New.
  const text = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
  S.drafts.new = text;
  writeDraft(text);
  S.mode = 'new';
  if (!opt('new', 'project')) {
    const s = S.status;
    S.opts.new.project = s.suggested_new_project || '';
  }
  try { localStorage.setItem('pedacito_mode', 'new'); } catch (e) {}
  S.ui.optsOpen = false;
  emit();
  setTimeout(() => { const el = $('input'); if (el) el.focus(); }, 30);
}
// Per-session profile/model override (WP-5403): switch ONLY the tab the page is
// showing, without touching the saved config or any sibling tab. A hosted tab
// can run alongside a local-GPU tab this way.
function switchSessionProfile(name) {
  const sid = S.activeSessionId;
  PDC.api('/api/sessions/' + encodeURIComponent(sid) + '/profile',
          { profile: name || '' }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not switch this tab\u2019s profile.', true);
    refreshState();
  });
}
function buildIndex(summarise) {
  PDC.api('/api/index', { summarise: summarise }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'busy', true);
    else if (j.detail) PDC.toast(j.detail);   // synchronous empty-workspace reply
    refreshState();
  }).catch(() => PDC.toast('Could not reach the GUI server to build the index.', true));
}
function setAutoRoute(on) {           // topbar toggle -> user config + reload
  PDC.api('/api/settings/set', { file: 'user', changes: { auto_route_specialties: !!on } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change Auto-delegate (specialist delegation)', true); return; }
      PDC.toast(on ? 'Auto-delegate on: specialist delegation sends each task to the profile whose specialty fits.'
                   : 'Auto-delegate off: specialist delegation is off; every task stays on the active profile.');
      refreshState();
    });
}
function setPostEditVerify(on) {      // topbar toggle -> user config + reload
  const s = S.status || {};
  let cmd = String(s.auto_verify || '').trim();
  if (on && !cmd) cmd = String(s.detected_test_command || '').trim();
  if (on && !cmd) {
    // No runner is evident: leave auto_verify empty (the cheap gates still
    // run) instead of writing a key that enables nothing.
    emit();
    PDC.toast('No test command detected, so auto_verify stays empty. Set test_command or auto_verify in config.toml; the syntax, static and contract gates and scoped impacted tests still run.', true);
    return;
  }
  PDC.api('/api/settings/set', { file: 'user', changes: { auto_verify: on ? cmd : '' } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change post-edit verification', true); return; }
      S.status.auto_verify = on ? cmd : '';
      emit();
      if (!on) {
        PDC.toast('Post-edit verify off: auto_verify cleared. The syntax, static and contract gates still run on every edit.');
      } else {
        PDC.toast('Post-edit verify on: ' + cmd + ' runs after each Auto task; failures feed the repair rounds.');
      }
      refreshState();
    });
}
function setReasoningEffort(level) {  // composer Options bar -> live + user config
  PDC.api('/api/effort', { level: level }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'could not set reasoning effort', true); return; }
    S.status.reasoning_effort = j.reasoning_effort || level;
    emit();
    PDC.toast(level === 'default'
      ? 'Reasoning effort: default (no reasoning_effort field is sent)'
      : 'Reasoning effort: ' + level + ' (sent as reasoning_effort to local-moe and reasoning APIs)');
  });
}

// ---- chat threads (the project's saved conversations) ----
// Threads live in `.pedacito/gui/threads/`; the switcher in the Chat head
// lists them, `+ New` starts another one without losing this one, and the
// page resyncs after any switch (message ids restart per thread).
function swapTranscript() {
  S.msgs = [];
  S.msgTick++;
  emit();
  refreshState();
}
function newThread() {
  PDC.api('/api/threads/new', { profile: S.status.profile || '' }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'could not start a new chat', true); return; }
    swapTranscript();
  });
}
function selectThread(id) {
  if (!id || id === S.status.active_thread_id) return;
  PDC.api('/api/threads/select', { id: id }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'could not open that chat', true); return; }
    swapTranscript();
  });
}
function renameThread() {
  const s = S.status;
  if (!s.active_thread_id) { PDC.toast('There is no open conversation to rename.', true); return; }
  const inp = h('input', { type: 'text', class: 'grow', value: s.thread_title || '',
                            maxlength: '120', spellcheck: false, autocomplete: 'off',
                            placeholder: 'a name for this conversation' });
  const go = () => {
    const t = (inp.value || '').trim();
    if (!t) { PDC.toast('A conversation needs a name.', true); return; }
    PDC.api('/api/threads/rename', { id: s.active_thread_id, title: t }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not rename', true); return; }
      PDC.toast('Conversation renamed to \u201c' + j.title + '\u201d.');
      swapTranscript();                     // re-poll: list, status and titles refresh
    });
  };
  const m = PDC.modal('Rename conversation', h('div', {},
      inp,
      h('div', { class: 'muted small-text', style: 'margin-top:8px',
        text: 'Hand-picked names stick: neither the first message nor Clear chat will overwrite this one.' })),
    [{ label: 'Cancel' }, { label: 'Rename', primary: true, onclick: go }],
    { narrow: true });
  inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); m.close(); go(); } });
  setTimeout(() => { inp.focus(); inp.select(); }, 30);
}
function deleteCurrentThread() {
  const s = S.status;
  PDC.confirm('Delete \u201c' + (s.thread_title || 'this conversation') +
              '\u201d?\n\nIts thread file under .pedacito/gui/threads/ is removed. This cannot be undone.',
              'Delete', true).then((ok) => {
    if (!ok) return;
    PDC.api('/api/threads/delete', { id: s.active_thread_id }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not delete', true); return; }
      PDC.toast('Conversation deleted.');
      swapTranscript();
    });
  });
}

// ---- run / stop / steer ----
function planIsComplete() {
  const p = S.plan || {};
  const tasks = p.tasks || [];
  return !!p.exists && tasks.length > 0
    && tasks.every((t) => t.status !== 'todo');
}
function markPlanGenerating(payload) {
  // A new Auto goal against a fully-ticked plan replaces it. Show that intent
  // immediately; applyPlanPayload swaps in the new checklist the moment the
  // planner writes it (before Task 1 begins).
  if (!payload || payload.mode !== 'auto' || !planIsComplete()) return;
  S.ui.planGenerating = true;
  S.ui.planGenFrom = { path: S.plan.path || '', text: S.plan.text || '',
                       mtime: S.plan.mtime || 0 };
  emit();
}
PDC.startRun = (payload, path) => {
  markPlanGenerating(payload);
  return PDC.api(path || '/api/run', payload).then((j) => {
    if (!j.ok) {
      PDC.toast(j.detail || 'could not start', true);
      if (!job()) { S.ui.planGenerating = false; S.ui.planGenFrom = null; }
    }
    refreshState();
    return j;
  }, (e) => {
    if (!job()) { S.ui.planGenerating = false; S.ui.planGenFrom = null; }
    throw e;
  });
};
function stop() {
  const j = S.status.job;
  if (j && !j.cancelled) { j.cancelled = true; emit(); }
  PDC.api('/api/stop', {}).then(refreshState);
}

// ---- How / Help -------------------------------------------------------------
function askHow(query) {
  query = (query || '').trim();
  if (!query) return;
  S.how.query = query;
  S.how.loading = true;
  S.how.error = '';
  S.how.answer = null;
  emit();
  PDC.api('/api/how', { query: query, use_model: !!S.how.useModel }).then((j) => {
    S.how.loading = false;
    if (j._status !== 200 || !j.ok) {
      S.how.error = j.detail || 'Could not build a help answer.';
    } else {
      S.how.answer = j;
    }
    emit();
  }, () => {
    S.how.loading = false;
    S.how.error = 'The GUI server did not answer.';
    emit();
  });
}
// ---- /btw side question -----------------------------------------------------
// POST /api/btw answers from a copy of the transcript; the reply stays in this
// overlay. A reply that lands while the overlay is collapsed raises the unread
// dot on the composer's /btw button.
function askBtw(question) {
  question = (question || '').trim();
  if (!question) return;
  S.btw.open = true;
  S.btw.unread = false;
  S.btw.busy = true;
  S.btw.query = question;
  S.btw.answer = null;
  S.btw.error = '';
  emit();
  const landed = () => { if (!S.btw.open) S.btw.unread = true; };
  PDC.api('/api/btw', { question: question }).then((j) => {
    S.btw.busy = false;
    if (j._status !== 200 || !j.ok) {
      S.btw.error = j.error || j.detail || 'The side question failed.';
    } else {
      S.btw.answer = j;
    }
    landed();
    emit();
  }, () => {
    S.btw.busy = false;
    S.btw.error = 'The GUI server did not answer.';
    landed();
    emit();
  });
}
function btwToggle() {
  S.btw.open = !S.btw.open;
  if (S.btw.open) S.btw.unread = false;
  emit();
}
function btwClose() {
  S.btw.open = false;
  emit();
}
function btwClear() {
  S.btw = { open: false, unread: false, busy: false, query: '', answer: null, error: '' };
  emit();
}
// The ? Help drawer is not part of the coding thread: clearing it resets only
// the drawer's own answer state and never POSTs /api/clear or touches the
// composer draft.
function clearHow() {
  S.how.query = '';
  S.how.answer = null;
  S.how.error = '';
  S.how.loading = false;
  S.how.draft = '';
  emit();
}
function helpOpen() { S.howDrawer.open = true; emit(); }
function helpClose() { S.howDrawer.open = false; emit(); }
function helpToggle() { if (S.howDrawer.open) helpClose(); else helpOpen(); }
function copyText(text) {
  const done = () => PDC.toast('Copied to the clipboard.');
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
  } else fallbackCopy(text, done);
}
function fallbackCopy(text, done) {
  const ta = h('textarea', { value: text, style: 'position:fixed;left:-9999px;top:0' });
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); done(); }
  catch (e) { PDC.toast('Copy failed; select the command manually.', true); }
  ta.remove();
}
function openSetting(name) {
  if (name === 'default_profile') { callSettings({ tab: 'profiles' }); return; }
  callSettings({ tab: 'all', search: name });
}

// ---- Task-vs-Auto suitability: live banner + pre-run choice ------------------
// While Auto is selected, a debounced POST /api/mode-check classifies the
// draft (the same deterministic helper the CLI/TUI nudge uses). A mismatch
// shows a clickable banner; clicking Run on a mismatched prompt opens the
// "Run as a single-pass Task instead?" confirmation unless the user already
// chose "Continue with Auto" for this exact draft.
let modeCheckTimer = 0;
function scheduleModeCheck(text) {
  clearTimeout(modeCheckTimer);
  const trimmed = (text || '').trim();
  if (S.ui.modeConfirm && S.ui.modeConfirm.text !== trimmed) {
    S.ui.modeConfirm = null;               // editing the draft drops the choice
    emit();
  }
  if (S.mode !== 'auto' || !trimmed) {
    if (S.ui.modeCheck) { S.ui.modeCheck = null; emit(); }
    return;
  }
  modeCheckTimer = setTimeout(() => {
    PDC.api('/api/mode-check', { text: trimmed, mode: 'auto' }).then((j) => {
      if (S.mode !== 'auto' || (S.drafts.auto || '').trim() !== trimmed) return;
      S.ui.modeCheck = { text: trimmed, mismatch: !!j.mismatch,
                         reason: j.reason || '' };
      if (!j.mismatch) S.ui.autoAck = null;
      emit();
    }, () => {});
  }, 350);
}
function carryDraftToTask() {
  const text = S.drafts.auto || '';
  S.drafts.task = text;
  S.drafts.auto = '';
  S.ui.modeCheck = null; S.ui.modeConfirm = null; S.ui.autoAck = null;
  S.mode = 'task';
  try { localStorage.setItem('pedacito_mode', 'task'); } catch (e) {}
  writeDraft(text);
  if (inputEl) inputEl.value = text;
  emit();
}
function switchToTaskMode() { carryDraftToTask(); }
function runAsTaskFromConfirm() {
  const text = S.ui.modeConfirm ? S.ui.modeConfirm.text : (S.drafts.auto || '');
  S.drafts.auto = text;
  carryDraftToTask();
  send();                                  // runs immediately in Task mode
}
function runAutoAnyway() {
  S.ui.autoAck = S.ui.modeConfirm ? S.ui.modeConfirm.text : (S.drafts.auto || '').trim();
  S.ui.modeConfirm = null;
  emit();
  send(true);                              // POST /api/auto with force_auto
}

// ---- Non-blocking secret guard: preflight + 3-way choice --------------------
// Before a request can leave for an external provider, POST /api/security/scan
// returns only masked findings. Localhost/LAN endpoints never ask. The user
// gets exactly the three choices the warning promises: acknowledge, redact,
// or cancel. Acknowledged fingerprints persist server-side.
function askSecurityChoice(scan) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const rows = (scan.findings || []).map((f) => h('li', {
      key: f.fingerprint, class: 'security-row'
    },
      h('code', { text: f.file + ':' + f.line }),
      h('span', { class: 'mask', text: '[' + f.kind + '] ' + f.masked_preview })));
    const body = h('div', {},
      h('p', { class: 'muted', style: 'margin-top:0',
        text: 'These credentials are about to be sent to ' +
          (scan.provider || 'an external provider') + ':' }),
      h('ul', { class: 'security-list' }, rows),
      h('p', { class: 'muted', text: 'Acknowledge & Send As-Is keeps the request unchanged and will not ask again for these keys. Redact Secrets & Send replaces each with <REDACTED_SECRET>.' }));
    PDC.modal('Secrets detected in this request', body, [
      { label: 'Cancel', onclick: () => done(null) },
      { label: 'Redact Secrets & Send', primary: true, onclick: () => done('redact') },
      { label: 'Acknowledge & Send As-Is', onclick: () => done('ack') }
    ], { wide: true, onClose: () => done(null) });
  });
}

async function securityPreflight(body) {
  let scan = null;
  try {
    scan = await PDC.api('/api/security/scan', {
      text: body.text || '', mode: body.mode || '',
      attachments: (body.attachments || [])
        .filter((a) => a && a.kind !== 'image')
        .map((a) => ({ name: a.name, text: a.text }))
    });
  } catch (e) { return { send: true, choice: '' }; }
  if (!scan || !scan.needs_confirmation) return { send: true, choice: '' };
  const choice = await askSecurityChoice(scan);
  if (!choice) return { send: false, choice: '' };
  if (choice === 'ack') {
    // Persist the prompt's fingerprints immediately: an acknowledged key
    // must not be raised again, even if this run is interrupted.
    const fps = (scan.findings || []).map((f) => f.fingerprint);
    if (fps.length) PDC.api('/api/security/ack', { fingerprints: fps }).catch(() => {});
  }
  return { send: true, choice: choice };
}

async function send(forceAuto) {
  const s = S.status, j = s.job;
  const text = (S.drafts[S.mode] || '').trim();
  const btwCmd = /^\/btw(?:\s+([\s\S]*))?$/i.exec(text);
  if (btwCmd) {
    S.drafts[S.mode] = '';
    if (inputEl) inputEl.value = '';
    clearDraft();
    const arg = (btwCmd[1] || '').trim();
    if (!arg) btwToggle();
    else if (arg.toLowerCase() === 'clear') btwClear();
    else askBtw(arg);
    return;
  }
  // /how <question> opens the ephemeral ? Help drawer. It never enters the
  // transcript, so the composer draft is the only thing it clears.
  const howCmd = /^\/how(?:\s+([\s\S]*))?$/i.exec(text);
  if (howCmd) {
    S.drafts[S.mode] = '';
    if (inputEl) inputEl.value = '';
    clearDraft();
    const question = (howCmd[1] || '').trim();
    helpOpen();
    if (question) askHow(question);
    return;
  }
  if (j) {
    if (!text) return;
    if (j.kind === 'task' && s.allow_steering) {
      PDC.api('/api/steer', { text: text }).then((r) => { if (!r.ok) PDC.toast(r.detail || 'not delivered', true); });
      S.drafts[S.mode] = '';
      if (inputEl) inputEl.value = '';
      clearDraft();
    }
    return;
  }
  if (!text && !S.attachments.length && !(S.mode === 'auto' && opt('auto', 'plan_file'))) { PDC.toast('Type something first.', true); return; }
  // Ask works with no project (the scratchpad); task/edit and auto need one.
  const needsProject = S.mode !== 'new' && S.mode !== 'explain' && S.mode !== 'how';
  if (needsProject && !s.root) { PDC.toast('Open a project first.', true); return; }
  if (needsProject && !s.has_index) { PDC.toast('Build the index first.', true); return; }
  if (S.mode === 'new' && !(opt('new', 'project') || '').trim()) {
    PDC.toast('Choose a target directory for the new project.', true); return;
  }
  const body = { mode: MODES[S.mode].run, text: text, attachments: S.attachments.slice() };
  OPTS[S.mode].forEach((d) => { body[d.k] = opt(S.mode, d.k); });
  // Explicit context pins from the `@` picker ride as a request-level list so
  // they survive edits to the prompt text. Prompt @mentions are parsed again
  // server-side; duplicates collapse there.
  if (S.pinned.length && (S.mode === 'task' || S.mode === 'auto'
                          || S.mode === 'explain')) {
    body.pinned = S.pinned.map((p) => p.insert || p.label)
      .filter(Boolean).map((s) => String(s).replace(/^@/, ''));
  }
  // The ✨ toggle forces Creative mode for this run; when off, the agent
  // still auto-detects design/UI tasks (creative_auto).
  if (S.mode === 'task' || S.mode === 'auto' || S.mode === 'new') body.creative = !!S.creative;
  // Split-stage hybrid: the architect's model rides along from the selected
  // profile; with the toggle off both architect fields clear so a previous
  // run's planner never leaks into this one.
  if (S.mode === 'task') {
    const ap = body.hybrid ? (body.architect_provider || s.architect_provider || '') : '';
    if (body.hybrid && !ap) { PDC.toast('Pick an Architect profile in Options first.', true); return; }
    body.architect_provider = ap;
    body.architect_model = ap ? ((s.profile_models || {})[ap] || '') : '';
  }
  // Send the topbar's model selection explicitly so a no-project New/Ask uses
  // the profile the user just picked, even before /api/state catches up.
  body.profile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (s.profile || '');
  if (S.mode === 'plan') { body.plan_only = true; body.apply = false; }
  if (S.mode === 'auto') {
    body.plan_only = !!body.plan_only;
    body.apply = !body.plan_only;      // Auto applies unless Plan only is ticked
    // Pre-run choice: a single-pass-looking prompt gets the Task-vs-Auto
    // confirmation before the multi-step loop starts (skip it when the user
    // already chose "Continue with Auto", forced Auto, or just wants a plan).
    if (!body.plan_only && !forceAuto && S.ui.autoAck !== text) {
      let mc = S.ui.modeCheck;
      if (!mc || mc.text !== text) {
        try {
          const j = await PDC.api('/api/mode-check', { text: text, mode: 'auto' });
          mc = { text: text, mismatch: !!j.mismatch, reason: j.reason || '' };
          S.ui.modeCheck = mc;
        } catch (e) { mc = null; }
      }
      if (mc && mc.mismatch) {
        S.ui.modeConfirm = { text: text, reason: mc.reason };
        emit();
        return;
      }
    }
    if (forceAuto) body.force_auto = true;
  }
  // Outbound secret preflight (external providers only): acknowledge, redact
  // or cancel before any bytes leave the machine. Local endpoints skip it.
  const pre = await securityPreflight(body);
  if (!pre.send) return;
  if (pre.choice === 'ack') body.acknowledge_secrets = true;
  else if (pre.choice === 'redact') body.redact_secrets = true;
  // "Run Auto Anyway" addresses the Auto alias directly with force_auto:true.
  // Pill modes with a text prompt go through the unified POST /api/chat with
  // the pill's mode; New Project and attachment-only runs keep /api/run.
  const viaChat = !!text && S.mode !== 'new' && !(S.mode === 'auto' && forceAuto);
  if (viaChat) { body.prompt = text; body.mode = MODES[S.mode].api; }
  const starter = (S.mode === 'auto' && forceAuto)
    ? PDC.api('/api/auto', body).then((j) => {
        if (!j.ok) PDC.toast(j.detail || 'could not start', true);
        refreshState();
        return j;
      })
    : PDC.startRun(body, viaChat ? '/api/chat' : '/api/run');
  starter.then((r) => {
    if (r.ok) {
      // A real New build switches the workspace on the server IMMEDIATELY
      // (before scaffolding): follow it now -- path box + state resync -- so
      // the build's progress streams into the new project's session, and
      // reset the one-shot Complex checkbox (it never carries to a next run).
      if (S.mode === 'new' && body.build !== 'preview') {
        const el = document.getElementById('path');
        if (el && document.activeElement !== el) el.value = body.project;
        S.opts.new = S.opts.new || {};
        S.opts.new.complex = false;
        saveOpts();
        refreshState();
      }
      S.drafts[S.mode] = '';
      if (inputEl) inputEl.value = '';
      clearDraft();
      S.attachments = []; stick.current = true; emit();
    }
  });
}


// ---- review (staged diff) ----
// Hunk-level selection: S.hsel[rel] is an array of accepted hunk indices
// when only part of a file is accepted; absent/null means "all hunks".
// S.sel[rel] stays the file-level switch (false = the file is dropped).

// ---- workspace panel (files / backups / logs) ----
function loadFiles(force) {
  if (!S.status.root) { S.ws.files = []; S.ws.indexed = []; return Promise.resolve(); }
  if (!force && S.ws.sig === (S.status.files_sig || '')) { emit(); return Promise.resolve(); }
  S.ws.loading = true; emit();
  return PDC.api('/api/files').then((j) => {
    S.ws.loading = false;
    if (j._status !== 200 || !Array.isArray(j.files)) { emit(); return; }
    S.ws.files = j.files;
    S.ws.indexed = j.indexed || [];
    S.ws.indexedSet = new Set(S.ws.indexed);
    S.ws.sig = j.sig || '';
    S.ws.truncated = !!j.truncated;
    emit();
  }, () => { S.ws.loading = false; emit(); });
}
function loadBackups(force) {
  if (!S.status.root) { S.ws.backups = []; emit(); return Promise.resolve(); }
  if (!force && S.ws.backups.length && Date.now() - S.ws.backupsAt < 4000) return Promise.resolve();
  return PDC.api('/api/backups').then((j) => {
    if (j._status === 200) { S.ws.backups = j.backups || []; S.ws.backupsAt = Date.now(); }
    emit();
  }, () => {});
}
// ---- live preview (project HTML framed read-only from /preview/) ----
function previewSrc(page, rev) {
  return '/preview/' + String(page).split('/').map(encodeURIComponent).join('/')
    + '?v=' + rev;                       // cache-buster: refresh must reload
}
function loadPreview(force) {
  if (!S.status.root) {
    if (S.ws.pages.length || S.ws.page) { S.ws.pages = []; S.ws.page = ''; emit(); }
    return Promise.resolve();
  }
  return PDC.api('/api/preview').then((j) => {
    if (j._status !== 200 || !Array.isArray(j.files)) return;
    S.ws.pages = j.files;
    if (!j.files.length) { S.ws.page = ''; emit(); return; }
    let page = S.ws.page;
    if (!page || j.files.indexOf(page) < 0) {
      let saved = '';
      try { saved = localStorage.getItem('pedacito_preview_page') || ''; } catch (e) {}
      page = j.files.indexOf(saved) >= 0 ? saved
        : (j.files.indexOf('index.html') >= 0 ? 'index.html' : j.files[0]);
    }
    const changed = page !== S.ws.page;
    S.ws.page = page;
    if (force || changed) S.ws.previewRev++;
    emit();
  }, () => {});
}
function setPreviewPage(p) {
  S.ws.page = p;
  try { localStorage.setItem('pedacito_preview_page', p); } catch (e) {}
  emit();
}
function openPreviewTab() {
  if (S.ws.page) window.open(previewSrc(S.ws.page, S.ws.previewRev), '_blank', 'noopener,noreferrer');
}

// ---- live runner: detected commands + a static web preview ----
function runnerSrc(page, rev) {
  return '/api/runner/preview/' + String(page).split('/').map(encodeURIComponent).join('/')
    + '?v=' + rev;
}
function loadRunnerTargets(force) {
  if (!S.status.root) {
    S.ws.targets = null; S.ws.runOut = null;
    if (S.ws.runPage) { S.ws.runPage = ''; emit(); }
    return Promise.resolve();
  }
  if (!force && S.ws.targets && Date.now() - S.ws.targetsAt < 4000) return Promise.resolve();
  return PDC.api('/api/runner/targets').then((j) => {
    if (j._status !== 200 || !j.ok) return;
    S.ws.targets = j;
    S.ws.targetsAt = Date.now();
    const pages = (j.web || []).map((p) => p.path);
    if (!S.ws.runPage || pages.indexOf(S.ws.runPage) < 0) {
      S.ws.runPage = pages.indexOf('index.html') >= 0 ? 'index.html' : (pages[0] || '');
      S.ws.runRev++;
    }
    const cmds = j.commands || [];
    if (!S.ws.runCmd || !cmds.some((c) => c.id === S.ws.runCmd)) {
      S.ws.runCmd = cmds.length ? cmds[0].id : '';
    }
    emit();
  }, () => {});
}
function setRunPage(p) { S.ws.runPage = p; S.ws.runRev++; emit(); }
function reloadRunnerPreview() { S.ws.runRev++; emit(); }
function openRunnerPreview() {
  if (S.ws.runPage) window.open(runnerSrc(S.ws.runPage, S.ws.runRev), '_blank', 'noopener,noreferrer');
}
function selectedRunnerCommand() {
  const t = S.ws.targets || {};
  return (t.commands || []).find((c) => c.id === S.ws.runCmd) || null;
}
function runProjectCommand() {
  if (!S.status.root || S.ws.runRunning) return;
  const custom = String(S.ws.runCustom || '').trim();
  const target = selectedRunnerCommand();
  const cmd = custom || (target && target.command) || '';
  if (!cmd) { PDC.toast('Pick a detected command or type one first.', true); return; }
  S.ws.runRunning = true; S.ws.runOut = null; emit();
  PDC.api('/api/runner/exec', { command: cmd }).then((j) => {
    S.ws.runRunning = false;
    S.ws.runOut = j;
    emit();
    if (j.ok) PDC.toast('Run finished: ' + (j.command || cmd));
  }, () => {
    S.ws.runRunning = false;
    PDC.toast('Runner request failed.', true);
    emit();
  });
}
function setPromptDraft(text, mode) {
  if (mode) S.mode = mode;
  S.drafts[S.mode] = text;
  writeDraft(text);
  try { localStorage.setItem('pedacito_mode', S.mode); } catch (e) {}
  emit();
  setTimeout(() => {
    if (inputEl) {
      inputEl.value = text;
      inputEl.focus();
      inputEl.selectionStart = inputEl.selectionEnd = text.length;
    }
  }, 30);
}
function fixRunnerCrash() {
  const out = S.ws.runOut;
  if (!out || out.ok) return;
  const parts = [
    'Fix this crash.', '',
    'Command: ' + (out.command || '(unknown command)'),
    'Exit code: ' + (out.exit_code == null ? '?' : out.exit_code),
  ];
  if (out.timed_out) parts.push('The command timed out.');
  if (out.traceback_summary) {
    parts.push('', 'Traceback:', String(out.traceback_summary));
  } else if (out.stderr) {
    parts.push('', 'stderr:', String(out.stderr).slice(-6000));
  } else if (out.stdout) {
    parts.push('', 'stdout:', String(out.stdout).slice(-4000));
  }
  parts.push('', 'Reproduce the failing command, find the cause, and fix it. '
    + 'Re-run the command afterwards and report the result.');
  setPromptDraft(parts.join('\n'), 'task');
  PDC.toast('Crash context put in the Task composer.');
}

// ---- time-travel checkpoints ----


function setWsTab(t) {
  if (S.ws.tab === t && !S.ui.wsCollapsed) {      // the tab already showing:
    if (t === 'files') loadFiles(true);           // click again = rescan
    else if (t === 'backups') loadBackups(true);
    else if (t === 'preview') loadPreview(true);  // click again = reload page
    else if (t === 'runner') { loadRunnerTargets(true); S.ws.runRev++; emit(); }
    else if (t === 'prompt') loadPromptReport(true);
    else if (t === 'trace') { loadTraceView(); if (PDC.traceRefresh) PDC.traceRefresh(); }
    return;
  }
  S.ws.tab = t;
  S.ui.wsCollapsed = false;
  try { localStorage.setItem('pedacito_ws_tab', t); } catch (e) {}
  if (t === 'files') loadFiles();
  if (t === 'backups') loadBackups();
  if (t === 'preview') loadPreview();
  if (t === 'runner') loadRunnerTargets(true);
  if (t === 'prompt') loadPromptReport();
  if (t === 'trace') loadTraceView();
  if (t === 'logs' && term) { term.follow = S.ui.termFollow; term.schedule(); }
  emit();
}
function fmtTime(t) {
  return t ? new Date(t * 1000).toLocaleString() : '';
}
function insertRef(rel) {                          // "@" the file into the
  const el = inputEl || $('input');                // chat composer
  const tok = '@' + rel;
  if (el) {
    el.value = (el.value ? (/\s$/.test(el.value) ? el.value : el.value + ' ') : '') + tok + ' ';
    S.drafts[S.mode] = el.value;
    el.focus();
    el.selectionStart = el.selectionEnd = el.value.length;
  } else {
    S.drafts[S.mode] = ((S.drafts[S.mode] || '') + (S.drafts[S.mode] && !/\s$/.test(S.drafts[S.mode]) ? ' ' : '') + tok + ' ');
  }
  PDC.toast('Added ' + tok + ' to the chat input.');
  emit();
}
function previewFile(rel) {                        // read-only file preview
  PDC.api('/api/file?path=' + encodeURIComponent(rel)).then((j) => {
    if (j._status !== 200) { PDC.toast(j.detail || 'could not read ' + rel, true); return; }
    let body;
    if (j.binary) {
      body = h('div', { class: 'tip', text: 'Binary file \u2014 ' + PDC.fmtInt(j.size) + ' bytes. No text preview.' });
    } else {
      const lines = String(j.text || '').replace(/\r\n/g, '\n').split('\n');
      const box = h('div', { class: 'pv' });
      lines.forEach((ln, i) => box.appendChild(h('div', { class: 'pv-line' },
        h('span', { class: 'pv-n', text: String(i + 1) }),
        h('span', { class: 'pv-t', text: ln }))));
      body = h('div', {}, box,
        j.truncated ? h('div', { class: 'muted small-text', text: 'Preview truncated at 600 KB.' }) : null);
    }
    PDC.modal(rel + ' \u00B7 ' + PDC.fmtInt(j.size) + ' bytes', body,
      [{ label: '\u2295 Use in chat', onclick: () => insertRef(rel) }], { wide: true });
  });
}
function restoreBackup(name) {
  if (!name) { PDC.toast('There is no backup snapshot to restore.', true); return; }
  PDC.confirm('Restore \u201c' + name + '\u201d?\n\nCopies the snapshot back over the working tree. Files changed since then are overwritten; files created since stay on disk.',
    'Restore', true).then((ok) => {
      if (!ok) return;
      PDC.api('/api/restore', { snapshot: name }).then((j) => {
        PDC.toast(j.detail || (j.ok ? 'restored' : 'failed'), !j.ok);
        refreshState(); loadFiles(true); loadBackups(true);
      });
    });
}

// ---- plan ----
PDC.applyPlanPayload = applyPlanPayload;

// ---- prompt budget inspector (read-only provenance) ----
PDC.loadPromptReport = loadPromptReport;
PDC.runPlan = function () {
  const info = S.plan || {};
  if (!info.exists) { PDC.toast('There is no plan to run yet.', true); return; }
  PDC.api('/api/plan/execute', {}).then((j) => {
    if (!j.ok) {
      PDC.toast(j.detail || PDC.t(
        'gui.plan.execute_error', null, 'Could not execute the plan.'), true);
      return;
    }
    PDC.toast(PDC.t('gui.plan.execute_started', null, 'Executing reviewed plan.'));
    refreshState();
  });
};

// ---- menu actions ----
function checkModel() { PDC.api('/api/check_model', {}).then(refreshState); }

// Quick-calibrate the profile shown in the header from the top bar. Same
// endpoint and wording as the Settings -> Model discovery card button.
// Hosted provider profiles are refused: calibration is local-only.
function calibrateProfile(name) {
  if (!name) { PDC.toast('No active profile to calibrate.', true); return; }
  const cal = (S.status.calibration || {})[name] || {};
  if (cal.is_hosted) {
    const model = (S.status.profile_models || {})[name] || S.status.model || '';
    PDC.toast('Calibration is only for local models. Profile \'' + name + '\' (' + model + ') is a hosted provider model and uses provider-table defaults automatically.', true);
    return;
  }
  const promptMsg = cal.is_image_model
    ? PDC.t('gui.cal.probe_image_confirm', { name: name },
        'Probe image profile \u201c' + name + '\u201d?\n\nRuns one fast 512\u00d7512 image check to verify the server and measure latency.')
    : 'Calibrate \u201c' + name + '\u201d?\n\nA short probe: a few timed calls to measure how fast this model answers, how long a prompt it can actually hold, and how reliably it uses tools. The result is stored in its model card and the tuned limits are written to the profile.';
  const okLabel = cal.is_image_model
    ? PDC.t('gui.cal.probe_image', null, 'Probe image')
    : 'Run it';
  PDC.confirm(promptMsg, okLabel).then((ok) => {
    if (!ok) return;
    PDC.api('/api/models/calibrate', { profile: name, mode: 'quick' }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
      PDC.toast((cal.is_image_model ? 'Probing image profile "' : 'Calibrating "') + name + '" \u2014 watch the Output tab.');
      refreshState();
    });
  });
}

// Calibrate Multiple lives in settings.js (it owns the settings payload); load
// that module on demand, exactly like the Settings dialog itself.
function calibrateAllProfiles() {
  if (PDC.calibrateAll) { PDC.calibrateAll(); return; }
  settingsPromise.then(() => { if (PDC.calibrateAll) PDC.calibrateAll(); });
}

// ---------------------------------------------------------------- benchmarks ---
// Model Benchmark Runner: pick a configured profile and one of the six
// built-in diagnostic projects. The server runs generation + both verification
// passes as a background job; this dialog polls /api/benchmarks and then shows
// the scorecard, the report, and a one-click switch into the generated folder.
function openBenchmarks() {
  const st = { catalog: [], profiles: [], profileModels: {}, recent: [],
               bench: '', profile: '', base: '', jobId: 0, timer: 0,
               running: false, last: null };
  const benchSel = h('select', { id: 'benchSelect' });
  const profSel = h('select', { id: 'benchProfile' });
  const baseIn = h('input', { type: 'text', class: 'mono grow', spellcheck: false,
    placeholder: 'optional output parent (defaults to a benchmarks/ folder)' });
  const desc = h('div', { class: 'bench-desc' });
  const statusLine = h('div', { class: 'bench-status' });
  const resultBox = h('div', { class: 'bench-result' });
  const recentBox = h('div', { class: 'bench-recent' });
  const runBtn = h('button', { class: 'primary', text: 'Run Benchmark' });
  const browseBtn = h('button', { text: 'Browse\u2026', onclick: () => {
    PDC.browse({ title: 'Choose an output parent folder', start: baseIn.value || st.base || '',
      pickLabel: 'Use this folder', onPick: (p) => { baseIn.value = p; } });
  } });

  const currentBench = () => st.catalog.find((b) => b.id === benchSel.value) || st.catalog[0];
  const refreshDesc = () => {
    const b = currentBench();
    clear(desc);
    if (!b) return;
    desc.appendChild(h('div', { class: 'bench-title' }, h('b', { text: b.title }),
      h('span', { class: 'tag', text: b.category })));
    desc.appendChild(h('div', { class: 'muted small-text', text: b.description }));
    desc.appendChild(h('div', { class: 'bench-tests', text: 'Exposes: ' + b.what_it_tests }));
    desc.appendChild(h('div', { class: 'muted small-text',
      text: b.checks + ' hidden rubric checks \u00b7 deliverables: ' + (b.deliverables || []).join(', ') }));
  };
  const fmt = (n) => PDC.fmtInt(n);
  const scorecard = (run) => {
    clear(resultBox);
    if (!run) return;
    const rub = run.rubric || { passed: 0, total: 0 };
    const mt = run.model_tests || { passed: 0, total: 0, ran: false, ok: false };
    const ok = rub.passed === rub.total && mt.ok;
    const warn = !ok && (rub.passed > 0 || mt.passed > 0);
    const box = h('div', { class: 'bench-score ' + (ok ? 'ok' : warn ? 'warn' : 'bad') });
    box.appendChild(h('div', { class: 'bench-score-head' },
      h('span', { class: 'bench-big', text: rub.passed + '/' + rub.total }),
      h('span', { class: 'muted', text: ' holdout rubric checks passed' }),
      h('span', { class: 'tag ' + (ok ? 'ok' : warn ? 'act' : ''), text: ok ? 'PASS' : warn ? 'PARTIAL' : 'FAIL' })));
    const grid = h('div', { class: 'bench-grid' });
    const metric = (label, value) => {
      grid.appendChild(h('div', { class: 'bench-metric' },
        h('span', { class: 'muted small-text', text: label }),
        h('b', { text: value })));
    };
    metric('Model tests', mt.ran ? (mt.passed + '/' + mt.total + (mt.ok ? ' passed' : ' failed')) : 'none generated');
    metric('Duration', Number(run.duration || 0).toFixed(1) + 's');
    metric('Tokens', fmt((run.stats || {}).total_tokens || 0));
    metric('Calls', fmt((run.stats || {}).calls || 0));
    metric('Repairs', fmt(run.repair_rounds || 0));
    metric('Profile', run.profile || 'default');
    box.appendChild(grid);
    if (run.svg_preview) {
      box.appendChild(h('figure', { class: 'bench-svg' },
        h('img', { src: run.svg_preview, alt: 'SVG drawing produced by the model' }),
        h('figcaption', { class: 'muted small-text', text: 'Rendered from the generated SVG (sandboxed image, scripts disabled).' })));
    }
    const shortcomings = run.shortcomings || [];
    if (shortcomings.length) {
      const list = h('ul', { class: 'bench-short' });
      shortcomings.slice(0, 10).forEach((s) => list.appendChild(h('li', { text: s })));
      box.appendChild(h('div', { class: 'bench-label', text: 'Shortcomings detected' }));
      box.appendChild(list);
    } else {
      box.appendChild(h('div', { class: 'tip', text: 'No shortcomings: every model test and holdout check passed.' }));
    }
    const actions = h('div', { class: 'row gap bench-actions' },
      h('button', { class: 'primary', text: 'Open Generated Project', onclick: () => {
        m.close();
        openProject(run.project_dir, run.profile || '');
      } }),
      h('button', { text: 'Copy project path', onclick: () => copyText(run.project_dir) }));
    box.appendChild(actions);
    box.appendChild(h('div', { class: 'muted small-text mono bench-path', text: run.project_dir || '' }));
    if (run.report) {
      const details = h('details', { class: 'bench-report' },
        h('summary', { text: 'BENCHMARK_REPORT.md' }),
        h('div', { class: 'md' }));
      render(html`<div class="md">${md(run.report)}</div>`, details.lastChild);
      box.appendChild(details);
    }
    resultBox.appendChild(box);
  };
  const showRecent = (runs) => {
    clear(recentBox);
    if (!runs || !runs.length) return;
    recentBox.appendChild(h('div', { class: 'bench-label', text: 'Recent runs' }));
    runs.slice(0, 8).forEach((r) => {
      const row = h('div', { class: 'bench-recent-row' },
        h('span', { class: 'tag', text: (r.rubric || {}).passed + '/' + (r.rubric || {}).total }),
        h('span', { class: 'bench-recent-title', text: (r.title || r.benchmark_id || '') + ' \u00b7 ' + (r.profile || 'default') }),
        h('span', { class: 'muted small-text', text: (r.started_at || '').replace('T', ' ').slice(0, 19) }));
      row.addEventListener('click', () => { st.last = r; scorecard(r); });
      recentBox.appendChild(row);
    });
  };
  const finish = (run) => {
    st.running = false;
    st.jobId = 0;
    runBtn.disabled = false;
    runBtn.textContent = 'Run Benchmark';
    st.last = run;
    statusLine.textContent = 'Finished.';
    scorecard(run);
    PDC.api('/api/benchmarks').then((j) => { if (j.ok) showRecent(j.recent || []); });
  };
  const poll = () => {
    clearTimeout(st.timer);
    PDC.api('/api/benchmarks').then((j) => {
      if (!j.ok) { statusLine.textContent = j.detail || 'Could not read benchmark status.'; return; }
      if (j.last_run && st.jobId && j.last_run.job_id === st.jobId) { finish(j.last_run); return; }
      if (!st.jobId) return;
      if (!j.job || j.job.id !== st.jobId) {
        st.running = false;
        runBtn.disabled = false;
        runBtn.textContent = 'Run Benchmark';
        statusLine.textContent = 'The benchmark job ended without a report; see Activity/Chat for the error.';
        return;
      }
      statusLine.textContent = 'Running\u2026 generation and verification can take a few minutes. Watch Activity/Chat for live progress.';
      st.timer = setTimeout(poll, 1500);
    }).catch(() => { st.timer = setTimeout(poll, 2500); });
  };
  const run = () => {
    const b = currentBench();
    if (!b) { PDC.toast('No benchmark selected.', true); return; }
    if (st.running) return;
    st.running = true;
    st.last = null;
    runBtn.disabled = true;
    runBtn.textContent = 'Running\u2026';
    clear(resultBox);
    statusLine.textContent = 'Starting\u2026';
    PDC.api('/api/benchmarks/run', {
      profile: profSel.value, benchmark_id: b.id, base_dir: baseIn.value.trim(),
    }).then((j) => {
      if (!j.ok) {
        st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Benchmark';
        statusLine.textContent = j.detail || 'Could not start the benchmark.';
        PDC.toast(j.detail || 'benchmark did not start', true);
        return;
      }
      st.jobId = j.job;
      statusLine.textContent = 'Running\u2026 watch Activity/Chat for live progress.';
      poll();
    }).catch((e) => {
      st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Benchmark';
      statusLine.textContent = 'Could not start the benchmark: ' + e;
    });
  };
  benchSel.addEventListener('change', () => { refreshDesc(); emit(); });
  runBtn.addEventListener('click', run);

  const body = h('div', { class: 'bench-wrap' },
    h('div', { class: 'bench-intro' },
      h('h4', { text: 'Test a profile against a diagnostic mini-project' }),
      h('div', { class: 'muted small-text', text: 'Pedacito generates the project with the selected profile, runs the model\u2019s own tests, then runs a hidden deterministic rubric. The generated folder is kept on disk.' })),
    h('div', { class: 'bench-form' },
      h('label', { class: 'bench-field' }, h('span', { text: 'Profile / model' }), profSel),
      h('label', { class: 'bench-field' }, h('span', { text: 'Benchmark task' }), benchSel)),
    desc,
    h('label', { class: 'bench-field' }, h('span', { text: 'Output parent directory' }),
      h('div', { class: 'row gap' }, baseIn, browseBtn)),
    h('div', { class: 'row gap bench-runrow' }, runBtn, statusLine),
    resultBox, recentBox);
  const m = PDC.modal('Model Benchmark Runner', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/benchmarks').then((j) => {
    if (!j.ok) { statusLine.textContent = j.detail || 'Could not load benchmarks.'; return; }
    st.catalog = j.benchmarks || [];
    st.profiles = j.profiles || [];
    st.profileModels = S.status.profile_models || {};
    st.base = j.default_base_dir || '';
    baseIn.value = st.base;
    clear(benchSel);
    st.catalog.forEach((b) => benchSel.appendChild(h('option', { value: b.id, text: b.title })));
    clear(profSel);
    const active = S.status.profile || '';
    const names = st.profiles;
    profSel.appendChild(h('option', { value: '', text: '(default' + (S.status.default_profile ? ': ' + S.status.default_profile : '') + ')' }));
    names.forEach((p) => profSel.appendChild(h('option', { value: p,
      text: p + (st.profileModels[p] ? ' \u00b7 ' + st.profileModels[p] : '') })));
    if (active && names.includes(active)) profSel.value = active;
    if (!st.catalog.length) { statusLine.textContent = 'No benchmarks are available.'; return; }
    benchSel.value = st.catalog[0].id;
    refreshDesc();
    showRecent(j.recent || []);
    if (j.last_run) scorecard(j.last_run);
  }).catch(() => { statusLine.textContent = 'Could not load the benchmark catalog.'; });
}
PDC.openBenchmarks = openBenchmarks;

// ------------------------------------------------------------------- arena ---
// The 2-model sandbox arena: one prompt, two contestants, each in an isolated
// copy of the workspace. The scorecard compares their diffs side by side; an
// Apply button adopts the winner between two checkpoints (undoable).
PDC.openArena = openArena;

// The eleven CSS-native gui_theme schemes (config.py's closed enum). Each has
// a full crafted palette block in app.css -- ansi colors, terminal, code and
// diff surfaces included -- and paints via the data-theme attribute. The
// engine's inline ten-token derivation must never overpaint them.
const CSS_SCHEMES = ['slate', 'light', 'daylight', 'nord', 'midnight',
  'jazz_solo', 'trapper_keeper', 'memphis_arcade', 'windbreaker',
  'high_contrast_dark', 'high_contrast_light'];
const CSS_SCHEME_META = {
  slate: { label: 'Slate \u00b7 GitHub Dark', bg: '#0d1117', accent: '#58a6ff' },
  light: { label: 'Light \u00b7 GitHub Light', bg: '#f6f8fa', accent: '#0969da' },
  daylight: { label: 'Daylight \u00b7 warm paper', bg: '#fcfaf2', accent: '#b54900' },
  nord: { label: 'Nord \u00b7 modern dark', bg: '#181825', accent: '#89b4fa' },
  midnight: { label: 'Midnight \u00b7 high contrast', bg: '#05070a', accent: '#38bdf8' },
  jazz_solo: { label: 'Jazz Cup \u00b7 1991 light', bg: '#f4f1ea', accent: '#009688' },
  memphis_arcade: { label: 'Memphis Arcade \u00b7 dark', bg: '#121324', accent: '#00e5ff' },
  trapper_keeper: { label: 'Trapper Keeper \u00b7 light', bg: '#eef2f9', accent: '#2541b2' },
  windbreaker: { label: 'Windbreaker \u00b7 1992 dark', bg: '#191326', accent: '#00d2b8' },
  high_contrast_dark: { label: 'High contrast \u00b7 dark (WCAG AAA)', bg: '#000000', accent: '#7fd4ff' },
  high_contrast_light: { label: 'High contrast \u00b7 light (WCAG AAA)', bg: '#ffffff', accent: '#00367a' },
};
function isCssScheme(name) { return CSS_SCHEMES.indexOf(name) >= 0; }

// The GUI colorscheme. The browser always gets it at once (localStorage, so
// theme.js can apply it before first paint); `userPick` additionally persists
// it as gui_theme in the user config through /api/settings/theme — purely
// cosmetic, so the project is never reloaded for it. If the write fails (no
// user config file yet, server gone), the choice stays browser-local.
let lastServerTheme = null;
let lastServerHighContrast = null;
function applyTheme(t, userPick) {
  if (!t) return;
  // A CSS-native scheme is taking over: drop any engine inline tokens and
  // cache so the crafted app.css block paints -- and survives the next reload.
  clearThemeTokens();
  if (t === 'slate') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', t);
  document.documentElement.dataset.themeName = t;
  try { localStorage.setItem('pedacito_theme', t); } catch (err) {}
  const btn = $('themeBtn');
  if (btn) btn.title = 'theme: ' + t + ' \u2014 open the Theme Manager';
  if (!userPick) return;
  PDC.api('/api/settings/theme', { gui_theme: t }).then((j) => {
    if (j && j.ok) {
      lastServerTheme = t;
      if (!j.persisted) PDC.toast('Theme kept in this browser: create a user config to store it in config.toml.');
    } else PDC.toast('Theme kept in this browser (config not written): ' + ((j && j.detail) || 'server error'), true);
  }).catch(() => PDC.toast('Theme kept in this browser (server unreachable).', true));
}
// ----------------------------------------------------- unified theme engine ---
// The ten-token schema in pedacito/themes.py drives every CSS variable below.
// Presets and user palettes arrive from /api/themes; the modal edits a local
// draft and applies it live before anything is saved.
const THEME_FIELDS = [
  ['bg', 'Background'], ['surface', 'Surface'],
  ['surface_alt', 'Surface alt'], ['text', 'Text'], ['muted', 'Muted text'],
  ['accent', 'Accent'], ['border', 'Border'], ['success', 'Success'],
  ['warning', 'Warning'], ['danger', 'Danger'],
];
const THEME_TOKEN_KEYS = THEME_FIELDS.map((f) => f[0]);

function themeContrast(hex) {
  const raw = String(hex || '').replace('#', '');
  if (raw.length !== 6) return '#ffffff';
  const r = parseInt(raw.slice(0, 2), 16);
  const g = parseInt(raw.slice(2, 4), 16);
  const b = parseInt(raw.slice(4, 6), 16);
  return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.55
    ? '#111111' : '#ffffff';
}

function themeCssProperties(t) {
  const mix = (a, b, pct) => 'color-mix(in srgb, ' + a + ' ' + pct + '%, ' + b + ')';
  return {
    '--bg': t.bg, '--surface': t.surface, '--surface-alt': t.surface_alt,
    '--text': t.text, '--muted': t.muted, '--accent': t.accent,
    '--border': t.border, '--success': t.success, '--warning': t.warning,
    '--danger': t.danger,
    '--panel': t.surface, '--panel2': t.surface_alt, '--panel3': t.surface_alt,
    '--line': t.border, '--line2': t.border, '--soft': t.surface_alt,
    '--ok': t.success, '--err': t.danger, '--warn': t.warning,
    '--accent-soft': mix(t.accent, t.surface, 22),
    '--accent-fg': themeContrast(t.accent),
    '--danger-fg': themeContrast(t.danger),
    '--add-bg': t.success, '--del-bg': t.danger,
    '--term-bg': t.bg, '--term-text': t.text, '--code-bg': t.surface,
    '--ansi-0': t.muted, '--ansi-1': t.danger, '--ansi-2': t.success,
    '--ansi-3': t.warning, '--ansi-4': t.accent, '--ansi-5': t.accent,
    '--ansi-6': t.accent, '--ansi-7': t.text,
  };
}

function applyThemeTokens(tokens, name) {
  if (!tokens) return;
  const css = themeCssProperties(tokens);
  const root = document.documentElement;
  Object.keys(css).forEach((key) => {
    if (css[key]) root.style.setProperty(key, css[key]);
  });
  root.style.colorScheme = themeContrast(tokens.bg) === '#111111' ? 'light' : 'dark';
  document.documentElement.dataset.themeName = name || '';
  const btn = $('themeBtn');
  if (btn && name) btn.title = 'theme: ' + name + ' \u2014 open the Theme Manager';
  try {
    localStorage.setItem('pedacito_theme_tokens', JSON.stringify(tokens));
    localStorage.setItem('pedacito_theme_css', JSON.stringify(css));
    localStorage.setItem('pedacito_theme_name', name || '');
  } catch (err) {}
}

function clearThemeTokens() {
  const root = document.documentElement;
  Object.keys(themeCssProperties({
    bg: '#000000', surface: '#000000', surface_alt: '#000000',
    text: '#000000', muted: '#000000', accent: '#000000',
    border: '#000000', success: '#000000', warning: '#000000',
    danger: '#000000',
  })).forEach((key) => root.style.removeProperty(key));
  root.style.colorScheme = '';
  try {
    localStorage.removeItem('pedacito_theme_tokens');
    localStorage.removeItem('pedacito_theme_css');
    localStorage.removeItem('pedacito_theme_name');
  } catch (err) {}
}

// Resolve which palette the GUI paints. gui_theme (config) is the source of
// truth for the nine CSS-native schemes: an explicit browser marker, or the
// server-injected data-theme attribute when no marker exists, wins over
// whatever palette sits in themes.json -- the engine must not flatten a
// crafted scheme into its ten-token derivation. `explicitEngine` marks a
// Theme Manager pick/save/delete, which always switches to the engine palette.
function applyThemePayload(payload, explicitEngine) {
  if (!payload || !payload.themes) return;
  paintThemePayload(payload, explicitEngine);
  applyHighContrast(payload);
}

// The universal high-contrast mode (WCAG AAA). The server computes the
// transformed ten tokens for the active palette; they are laid over whatever
// paint the palette chose, so CSS-native schemes get the same treatment.
// Off means the attribute and the overlay are both removed.
function applyHighContrast(payload) {
  const root = document.documentElement;
  if (!payload.high_contrast) {
    root.removeAttribute('data-high-contrast');
    return;
  }
  root.setAttribute('data-high-contrast', 'true');
  const painted = root.dataset.themeName || '';
  const tokens = (payload.high_contrast_tokens || {})[painted];
  if (tokens) applyThemeTokens(tokens, painted);
}

function paintThemePayload(payload, explicitEngine) {
  const active = payload.active_theme;
  const tokens = payload.themes[active];
  if (!tokens) return;
  let marker = '';
  try { marker = localStorage.getItem('pedacito_theme') || ''; } catch (err) {}
  const attr = document.documentElement.getAttribute('data-theme') || '';
  if (!explicitEngine) {
    if (isCssScheme(marker)) {
      clearThemeTokens();
      if (marker === 'slate') document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', marker);
      document.documentElement.dataset.themeName = marker;
      return;
    }
    if (!marker && isCssScheme(attr)) {
      clearThemeTokens();
      document.documentElement.dataset.themeName = attr;
      try { localStorage.setItem('pedacito_theme', attr); } catch (err) {}
      return;
    }
  }
  // Engine-native: an explicit Theme Manager pick, or no CSS preference
  // anywhere. The built-in presets ARE the nine crafted gui_theme schemes,
  // so let their app.css blocks paint the full palette instead of the
  // flattened token derivation; only custom palettes use inline tokens.
  if (isCssScheme(active)) {
    // A CSS-native selection paints the saved gui_theme, the same scheme the
    // Theme Manager labels Active, unless an explicit engine pick says otherwise.
    const css = (!explicitEngine && isCssScheme(payload.gui_theme)) ? payload.gui_theme : active;
    clearThemeTokens();
    if (css === 'slate') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', css);
    document.documentElement.dataset.themeName = css;
    try { localStorage.setItem('pedacito_theme', css); } catch (err) {}
  } else {
    applyThemeTokens(tokens, active);
    document.documentElement.removeAttribute('data-theme');
    document.documentElement.dataset.themeName = active;
    try { localStorage.setItem('pedacito_theme', active); } catch (err) {}
  }
}

function loadActiveTheme() {
  return PDC.api('/api/themes').then((j) => {
    if (j && j.ok) applyThemePayload(j);
    return j;
  }).catch(() => null);
}

// Turn the universal high-contrast mode on or off (config + shared themes.json
// flag, via the server), repaint, and resync the state poll.
function setHighContrast(on) {
  return PDC.api('/api/themes/high-contrast', { on: !!on }).then((j) => {
    if (j && j.ok) {
      applyThemePayload(j);
      if (PDC.refreshState) PDC.refreshState();
    }
    return j;
  }).catch(() => null);
}
PDC.setHighContrast = setHighContrast;

function expandThemeHex(value) {
  let text = String(value || '').trim();
  if (!text.startsWith('#')) text = '#' + text;
  if (/^#[0-9a-f]{3}$/i.test(text)) {
    text = '#' + text.slice(1).split('').map((c) => c + c).join('');
  }
  return /^#[0-9a-f]{6}$/i.test(text) ? text.toLowerCase() : null;
}

function openThemeManager() {
  PDC.api('/api/themes').then((j) => {
    if (!j || !j.ok) {
      PDC.toast('Could not load themes: ' + ((j && j.detail) || 'server error'), true);
      return;
    }
    showThemeManager(j);
  }).catch(() => PDC.toast('Could not load themes (server unreachable).', true));
}

function showThemeManager(initial) {
  let marker0 = '';
  try { marker0 = localStorage.getItem('pedacito_theme') || ''; } catch (err) {}
  const attr0 = document.documentElement.getAttribute('data-theme') || '';
  const st = {
    themes: initial.themes || {},
    builtin: new Set(initial.builtin_names || []),
    active: initial.active_theme,
    project: initial.project_theme || null,
    draft: { ...(initial.themes[initial.active_theme] || {}) },
    cssSchemes: initial.css_schemes || [],
    // Which family the GUI currently paints: a CSS-native gui_theme scheme
    // (crafted app.css block) or an engine palette (inline ten tokens).
    mode: isCssScheme(marker0) ? 'css'
      : (marker0 ? 'engine'
        : (isCssScheme(attr0) ? 'css'
          : (isCssScheme(initial.active_theme) ? 'css' : 'engine'))),
    cssActive: '',
  };
  // gui_theme (the server's saved scheme) labels the CSS-native Active pill.
  st.cssActive = st.mode === 'css'
    ? (isCssScheme(initial.gui_theme) ? initial.gui_theme
      : (marker0 || attr0 || initial.active_theme || 'slate')) : '';
  const grid = h('div', { class: 'theme-grid', id: 'themeGrid' });
  const editor = h('div', { class: 'theme-editor' });
  const status = h('div', { class: 'theme-status', id: 'themeStatus' });
  const nameInp = h('input', { type: 'text', class: 'theme-name',
    id: 'themeName', placeholder: 'custom theme name', spellcheck: 'false',
    autocomplete: 'off' });
  const rows = {};
  let selected = st.active;

  const say = (text, tone) => {
    status.textContent = text || '';
    status.className = 'theme-status' + (tone ? ' ' + tone : '');
  };
  const preview = () => applyThemeTokens(st.draft, nameInp.value.trim() || selected);

  function syncInputs(tokens) {
    THEME_FIELDS.forEach(([key]) => {
      if (!rows[key]) return;
      rows[key].color.value = tokens[key] || '#000000';
      rows[key].text.value = tokens[key] || '';
    });
  }

  function renderGrid() {
    clear(grid);
    // The nine crafted gui_theme schemes first: they paint their full app.css
    // palette and persist as gui_theme, exactly like the Settings enum.
    st.cssSchemes.forEach((name) => {
      const meta = CSS_SCHEME_META[name] || {};
      const sw = h('span', { class: 'sw',
        style: 'background:' + (meta.bg || '#808080')
          + ';border-color:' + (meta.accent || '#808080') });
      grid.appendChild(h('button', {
        class: 'theme-pill'
          + (st.mode === 'css' && name === st.cssActive ? ' on' : ''),
        title: name,
        onclick: () => selectCssScheme(name),
      }, sw, h('span', { text: meta.label || name })));
    });
    const custom = Object.keys(st.themes).filter((n) => !st.builtin.has(n)).sort();
    // The built-in presets are the crafted schemes above -- one pill each,
    // not a second engine pill for the same name.
    const names = Array.from(st.builtin)
      .filter((n) => st.cssSchemes.indexOf(n) < 0).concat(custom);
    names.forEach((name) => {
      const t = st.themes[name];
      if (!t) return;
      const sw = h('span', { class: 'sw',
        style: 'background:' + t.accent + ';border-color:' + t.border });
      grid.appendChild(h('button', {
        class: 'theme-pill'
          + (st.mode === 'engine' && name === st.active ? ' on' : ''),
        title: name,
        onclick: () => selectTheme(name),
      }, sw, h('span', { text: name }),
        st.builtin.has(name) ? null : h('span', {
          class: 'small-text', text: 'custom' })));
    });
  }

  function selectCssScheme(name) {
    // applyTheme clears the engine tokens, paints the crafted CSS block and
    // persists gui_theme through /api/settings/theme (browser-local fallback).
    applyTheme(name, true);
    st.mode = 'css';
    st.cssActive = name;
    renderGrid();
    say('Active: ' + ((CSS_SCHEME_META[name] || {}).label || name), 'ok');
  }

  function selectTheme(name) {
    say('Switching to ' + name + '\u2026');
    PDC.api('/api/themes/select', { name }).then((j) => {
      if (!j || !j.ok) { say((j && j.detail) || 'Could not switch theme.', 'err'); return; }
      st.themes = j.themes || st.themes;
      st.builtin = new Set(j.builtin_names || []);
      st.active = j.active_theme;
      st.project = j.project_theme || null;
      selected = st.active;
      st.draft = { ...(st.themes[selected] || {}) };
      nameInp.value = st.builtin.has(selected) ? '' : selected;
      syncInputs(st.draft);
      applyThemePayload(j, true);
      st.mode = 'engine';
      renderGrid();
      delBtn.disabled = st.builtin.has(selected);
      say('Active: ' + selected + (st.project ? ' (project override)' : ''), 'ok');
    }).catch(() => say('Could not switch theme.', 'err'));
  }

  THEME_FIELDS.forEach(([key, label]) => {
    const color = h('input', { type: 'color', value: st.draft[key] || '#000000',
      title: label });
    const text = h('input', { type: 'text', value: st.draft[key] || '',
      spellcheck: 'false', autocomplete: 'off' });
    color.addEventListener('input', () => {
      text.value = color.value;
      st.draft[key] = color.value;
      preview();
    });
    text.addEventListener('input', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        color.value = value;
        st.draft[key] = value;
        preview();
      }
    });
    text.addEventListener('blur', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        text.value = value;
        color.value = value;
        st.draft[key] = value;
        preview();
      } else {
        text.value = st.draft[key] || '';
      }
    });
    rows[key] = { color, text };
    editor.append(h('div', { class: 'theme-row' },
      h('span', { class: 'theme-key', text: label }), color, text));
  });

  const saveBtn = h('button', { class: 'primary', text: 'Save Custom Theme',
    id: 'themeSave', onclick: () => {
      const name = nameInp.value.trim();
      if (!name) { say('Enter a custom theme name first.', 'err'); nameInp.focus(); return; }
      const tokens = {};
      for (const key of THEME_TOKEN_KEYS) {
        const value = expandThemeHex(st.draft[key]);
        if (!value) { say('Invalid color for ' + key + '.', 'err'); return; }
        tokens[key] = value;
      }
      PDC.api('/api/themes/save', { name, tokens }).then((j) => {
        if (!j || !j.ok) { say((j && j.detail) || 'Could not save theme.', 'err'); return; }
        st.themes = j.themes || st.themes;
        st.builtin = new Set(j.builtin_names || []);
        st.active = j.active_theme;
        st.project = j.project_theme || null;
        selected = j.active_theme;
        st.draft = { ...(st.themes[selected] || tokens) };
        nameInp.value = selected;
        syncInputs(st.draft);
        applyThemePayload(j, true);
        st.mode = 'engine';
        renderGrid();
        delBtn.disabled = false;
        say('Saved and activated ' + selected + '.', 'ok');
      }).catch(() => say('Could not save theme.', 'err'));
    } });

  const delBtn = h('button', { class: 'danger', text: 'Delete Custom Theme',
    id: 'themeDelete', onclick: () => {
      const name = nameInp.value.trim() || selected;
      if (st.builtin.has(name) || !st.themes[name] || st.builtin.has(selected)
          && name === selected) {
        say('Built-in presets cannot be deleted.', 'err');
        return;
      }
      PDC.confirm('Delete the custom theme \u201c' + name + '\u201d?', 'Delete', true)
        .then((ok) => {
          if (!ok) return;
          PDC.api('/api/themes/delete', { name }).then((j) => {
            if (!j || !j.ok) { say((j && j.detail) || 'Could not delete theme.', 'err'); return; }
            st.themes = j.themes || st.themes;
            st.builtin = new Set(j.builtin_names || []);
            st.active = j.active_theme;
            st.project = j.project_theme || null;
            selected = j.active_theme;
            st.draft = { ...(st.themes[selected] || {}) };
            nameInp.value = st.builtin.has(selected) ? '' : selected;
            syncInputs(st.draft);
            applyThemePayload(j, true);
            st.mode = 'engine';
            renderGrid();
            delBtn.disabled = st.builtin.has(selected);
            say('Deleted ' + name + '. Active: ' + selected + '.', 'ok');
          }).catch(() => say('Could not delete theme.', 'err'));
        });
    } });

  const importBox = h('textarea', { class: 'theme-import', id: 'themeImport',
    placeholder: '{"name":"my-theme","tokens":{"bg":"#101418", ...}}\n'
      + 'or just the ten-token object',
    spellcheck: 'false' });
  const importBtn = h('button', { text: 'Import / Paste JSON',
    id: 'themeImportBtn', onclick: () => {
      try {
        const parsed = JSON.parse(importBox.value || '{}');
        const tokens = parsed.tokens || parsed.theme || parsed;
        const clean = {};
        for (const key of THEME_TOKEN_KEYS) {
          const value = expandThemeHex(tokens[key]);
          if (!value) throw new Error('missing or invalid ' + key);
          clean[key] = value;
        }
        st.draft = clean;
        if (parsed.name) nameInp.value = String(parsed.name);
        syncInputs(clean);
        preview();
        say('Imported palette \u2014 review it, then Save Custom Theme.', 'ok');
      } catch (err) {
        say('Could not import: ' + (err && err.message ? err.message : 'invalid JSON'), 'err');
      }
    } });

  const hcChk = h('input', { type: 'checkbox', id: 'themeHighContrast',
    checked: !!initial.high_contrast });
  hcChk.addEventListener('change', () => {
    const on = !!hcChk.checked;
    say(on ? 'Turning on high contrast\u2026' : 'Turning off high contrast\u2026');
    setHighContrast(on).then((j) => {
      if (!j || !j.ok) {
        hcChk.checked = !on;
        say((j && j.detail) || 'Could not change high contrast.', 'err');
        return;
      }
      st.themes = j.themes || st.themes;
      applyThemePayload(j, st.mode === 'engine');
      say('High contrast ' + (on ? 'on' : 'off') + ' \u2014 WCAG AAA for every theme.', 'ok');
    });
  });
  const hcRow = h('label', { class: 'chk theme-hc', title: 'WCAG AAA contrast for any theme (GUI and TUI)' },
    hcChk, ' ', PDC.t('gui.theme.high_contrast', null, 'High contrast (WCAG AAA)'));

  const content = h('div', {},
    h('div', { class: 'theme-hint',
      text: 'GUI schemes paint their full crafted palette and save as gui_theme. '
        + 'Presets and custom palettes are shared with the terminal TUI. '
        + 'Edit any of the ten colors for a live preview.' }),
    hcRow,
    grid,
    h('div', { class: 'theme-hint', text: 'Active palette \u2014 ten shared tokens' }),
    editor,
    h('div', { class: 'theme-actions' }, nameInp, saveBtn, delBtn),
    status,
    h('div', { class: 'theme-hint', text: 'Import / Paste JSON' }),
    importBox,
    h('div', { class: 'theme-actions' }, importBtn));
  PDC.modal('Theme Manager & Custom Color Editor', content, [{ label: 'Close' }],
    { wide: true, onClose: () => loadActiveTheme() });
  syncInputs(st.draft);
  renderGrid();
  if (!st.builtin.has(selected)) nameInp.value = selected;
  delBtn.disabled = st.builtin.has(selected);
  const activeName = st.mode === 'css' && st.cssActive ? st.cssActive : st.active;
  if (st.project) say('Active: ' + activeName + ' (project override)', 'ok');
  else say('Active: ' + activeName, 'ok');
}
PDC.openThemes = openThemeManager;

function clearTerm() { PDC.api('/api/term_clear', {}); }
function restoreDialog() {
  const snaps = S.status.snapshots || [];
  const sel = h('select', {}, snaps.map((n, i) => h('option', { value: n, text: n + (i === 0 ? '  (newest)' : '') })));
  PDC.modal('Restore a backup', h('div', {}, h('p', { text: 'Copies the chosen snapshot back over the working tree. Files changed since then are overwritten; files created since stay on disk.' }), sel), [
    { label: 'Cancel' },
    { label: 'Restore', danger: true, onclick: () => {
      PDC.api('/api/restore', { snapshot: sel.value }).then((j) => { PDC.toast(j.detail || (j.ok ? 'restored' : 'failed'), !j.ok); refreshState(); });
    } }], { narrow: true });
}

// Deterministic symbol rename: the server moves every exact
// identifier through the tokenizer / tree-sitter, so strings and comments that
// merely contain the old name survive and no model tokens are spent. Preview
// first (nothing written), then Rename (originals snapshotted, so "Restore
// from a backup" undoes it).
function renameSymbolDialog() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return; }
  const oldInp = h('input', { type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'current name, e.g. compute_total' });
  const newInp = h('input', { type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'new name' });
  const scopeInp = h('input', { type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'optional: src/orders.py (only it plus its importers)' });
  const out = h('pre', { class: 'diffwrap', style: 'max-height:46vh;overflow:auto;margin:8px 0 0' });
  const row = (label, input) => h('div', { style: 'display:flex;gap:8px;align-items:center;margin-bottom:6px' },
    h('label', { class: 'muted small-text', style: 'min-width:88px', text: label }), input);
  const body = h('div', {},
    row('Rename', oldInp), row('To', newInp), row('Scope file', scopeInp),
    h('div', { class: 'muted small-text', text: 'Exact identifier nodes only (definitions, imports, call sites). Strings and comments are never touched. Python, JavaScript/TypeScript, Go and Rust.' }),
    out);
  const payload = (apply) => {
    const old = (oldInp.value || '').trim(), nw = (newInp.value || '').trim();
    if (!old || !nw) { PDC.toast('Both names are required.', true); return null; }
    if (old === nw) { PDC.toast('The new name equals the old one.', true); return null; }
    const p = { old: old, new: nw, apply: apply };
    const scope = (scopeInp.value || '').trim();
    if (scope) p.file = scope;
    return p;
  };
  const show = (j) => {
    if (!j.ok) { out.textContent = j.detail || j.error || 'rename failed'; return; }
    if (!(j.files_modified || []).length) {
      out.textContent = 'No exact identifier occurrence found' +
        (j.skipped && j.skipped.length ? '\nskipped: ' + j.skipped.slice(0, 8).join('\n') : '');
      return;
    }
    const head = (j.dry_run ? 'would rename ' : 'renamed ') + j.total_replacements +
      ' occurrence(s) in ' + j.files_modified.length + ' file(s)\n';
    const diffs = j.files_modified.map((rel) => rel + ' (' + (j.per_file[rel] || 0) + ')\n' +
      (j.diffs[rel] || '')).join('\n');
    out.textContent = head + '\n' + diffs;
  };
  const m = PDC.modal('Rename a symbol across the project', body, [
    { label: 'Cancel' },
    { label: 'Preview', stay: true, onclick: () => {
      const p = payload(false);
      if (p) PDC.api('/api/refactor/rename', p).then(show).catch(() => PDC.toast('server unreachable', true));
    } },
    { label: 'Rename', danger: true, onclick: (close) => {
      const p = payload(true);
      if (!p) return false;
      PDC.api('/api/refactor/rename', p).then((j) => {
        show(j);
        if (j.ok && (j.files_modified || []).length) {
          PDC.toast(j.total_replacements + ' occurrence(s) renamed in ' + j.files_modified.length +
            ' file(s)' + (j.backup ? '; backup: ' + j.backup : '') + '.');
          refreshState();
        } else if (!j.ok) PDC.toast(j.detail || j.error || 'rename refused', true);
      }).catch(() => PDC.toast('server unreachable', true));
      return false;                      // keep the dialog open to read the result
    } }], { wide: true });
  setTimeout(() => { oldInp.focus(); }, 30);
  return m;
}

// ------------------------------------------------------------------ image generation dialog ---
function imageGenDialog() {
  const s = S.status || {};
  const calMap = s.calibration || {};
  const models = s.profile_models || {};
  const imgProfiles = Object.keys(calMap).filter((n) => calMap[n] && calMap[n].is_image_model);
  const activeProf = s.profile || s.default_profile || '';
  const initialProf = imgProfiles.indexOf(activeProf) >= 0 ? activeProf : (imgProfiles[0] || '');

  const promptEl = h('textarea', {
    id: 'imgGenPrompt',
    rows: '3',
    placeholder: PDC.t('gui.image.prompt_ph', null, 'Describe the image to generate\u2026'),
  });
  const negEl = h('input', {
    id: 'imgGenNeg',
    type: 'text',
    placeholder: PDC.t('gui.image.negative_ph', null, 'Optional negative prompt (what to avoid)'),
  });
  const seamlessGuidance = PDC.t(
    'gui.image.seamless_guidance', null,
    'seamless tileable texture, edge-to-edge, no visible borders or seams, repeating pattern, seamlessly wrapping edges');
  const presetSel = h('select', { id: 'imgGenPreset' });
  [
    ['', PDC.t('gui.image.preset_none', null, 'None')],
    ['seamless', PDC.t('gui.image.preset_seamless', null, 'Seamless tileable texture')],
  ].forEach(([value, text]) => presetSel.appendChild(h('option', { value, text })));
  presetSel.addEventListener('change', () => {
    if (presetSel.value !== 'seamless') return;
    const current = (promptEl.value || '').trim();
    if (current.toLowerCase().indexOf('seamless tileable') >= 0
        || current.toLowerCase().indexOf(seamlessGuidance.toLowerCase()) >= 0) return;
    promptEl.value = (current ? current.replace(/[.,\s]+$/, '') + '. ' : '')
      + seamlessGuidance;
  });
  const profSel = h('select', { id: 'imgGenProfile' });
  if (imgProfiles.length) {
    imgProfiles.forEach((n) => {
      const m = models[n] ? ' \u00B7 ' + models[n] : '';
      const optEl = h('option', { value: n, text: n + m });
      if (n === initialProf) optEl.selected = true;
      profSel.appendChild(optEl);
    });
  } else {
    profSel.appendChild(h('option', { value: '', text: PDC.t('gui.image.no_profile', null, '(no image profile configured)') }));
    profSel.disabled = true;
  }

  const sizes = ['512x512', '768x768', '1024x1024', '1024x768', '768x1024'];
  const sizeSel = h('select', { id: 'imgGenSize' });
  sizes.forEach((sz) => {
    const o = h('option', { value: sz, text: sz });
    if (sz === '1024x1024') o.selected = true;
    sizeSel.appendChild(o);
  });
  const stepsEl = h('input', { id: 'imgGenSteps', type: 'number', min: '1', max: '150', step: '1', placeholder: 'auto' });
  const seedEl = h('input', { id: 'imgGenSeed', type: 'number', step: '1', placeholder: 'random' });
  const outEl = h('input', {
    id: 'imgGenOut',
    type: 'text',
    class: 'mono',
    spellcheck: false,
    placeholder: PDC.t('gui.image.out_ph', null, 'Optional save path (e.g. assets/hero.png)'),
  });
  const tileChk = h('input', { id: 'imgGenTilePreview', type: 'checkbox' });
  const tileGrid = h('div', { class: 'img-gen-tile-grid', id: 'imgGenTileGrid', hidden: true });
  const tileImgs = [];
  for (let i = 0; i < 4; i += 1) {
    const tile = h('img', {
      alt: PDC.t('gui.image.tile_preview_alt', null, '2x2 tiled texture preview'),
    });
    tileImgs.push(tile);
    tileGrid.appendChild(tile);
  }
  const tileToggle = h('label', {
    class: 'img-gen-toggle',
    title: PDC.t('gui.image.tile_preview_title', null,
      'Repeat the image 2x2 to check whether opposite edges meet without a seam'),
  }, tileChk, h('span', {
    text: PDC.t('gui.image.tile_preview', null, '2x2 tile preview'),
  }));

  const statusEl = h('div', { class: 'img-gen-status muted small-text' });
  const previewWrap = h('div', { class: 'img-gen-preview', hidden: true });
  const previewImg = h('img', { alt: PDC.t('gui.image.preview_alt', null, 'Generated image preview') });
  const metaRow = h('div', { class: 'img-gen-meta' });
  const metaText = h('span', { class: 'mono small-text grow' });
  let lastRelPath = '';
  let lastImageSrc = '';
  const paintPreview = () => {
    const tiled = !!tileChk.checked && !!lastImageSrc;
    previewImg.hidden = tiled;
    tileGrid.hidden = !tiled;
    if (tiled) tileImgs.forEach((im) => { im.src = lastImageSrc; });
  };
  tileChk.addEventListener('change', paintPreview);
  const copyBtn = h('button', {
    type: 'button',
    class: 'small',
    text: PDC.t('gui.image.copy_path', null, 'Copy path'),
    onclick: () => {
      if (!lastRelPath) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(lastRelPath).then(
          () => PDC.toast(PDC.t('gui.image.path_copied', { path: lastRelPath }, 'Copied: ' + lastRelPath)),
          () => PDC.toast(lastRelPath)
        );
      } else {
        PDC.toast(lastRelPath);
      }
    },
  });
  metaRow.appendChild(metaText);
  metaRow.appendChild(copyBtn);
  previewWrap.appendChild(previewImg);
  previewWrap.appendChild(tileGrid);
  previewWrap.appendChild(metaRow);

  const field = (label, el) => h('label', { class: 'img-gen-field' },
    h('span', { class: 'muted small-text', text: label }), el);

  const body = h('div', { class: 'img-gen-dialog' },
    !imgProfiles.length ? h('div', { class: 'note-box', text: PDC.t('gui.image.setup_hint', null, 'No image profile detected yet. Scan a local image server (e.g. Lemonade sd-cpp) or add a profile with modality = "image" in Settings.') }) : null,
    field(PDC.t('gui.image.prompt_label', null, 'Prompt'), promptEl),
    field(PDC.t('gui.image.negative_label', null, 'Negative prompt (optional)'), negEl),
    h('div', { class: 'img-gen-grid' },
      field(PDC.t('gui.image.profile_label', null, 'Image profile'), profSel),
      field(PDC.t('gui.image.size_label', null, 'Size'), sizeSel),
      field(PDC.t('gui.image.preset_label', null, 'Preset'), presetSel),
      field(PDC.t('gui.image.steps_label', null, 'Steps (optional)'), stepsEl),
      field(PDC.t('gui.image.seed_label', null, 'Seed (optional)'), seedEl),
    ),
    field(PDC.t('gui.image.out_label', null, 'Save path (optional)'), outEl),
    tileToggle,
    statusEl,
    previewWrap,
  );

  let busy = false;
  const doGenerate = () => {
    if (busy) return false;
    const prompt = (promptEl.value || '').trim();
    if (!prompt) {
      PDC.toast(PDC.t('gui.image.prompt_required', null, 'Enter a prompt first.'), true);
      promptEl.focus();
      return false;
    }
    const payload = {
      prompt: prompt,
      size: sizeSel.value || '1024x1024',
    };
    const neg = (negEl.value || '').trim();
    if (neg) payload.negative_prompt = neg;
    if (profSel.value) payload.profile = profSel.value;
    const stepsVal = parseInt(stepsEl.value, 10);
    if (!isNaN(stepsVal) && stepsVal > 0) payload.steps = stepsVal;
    const seedVal = parseInt(seedEl.value, 10);
    if (!isNaN(seedVal)) payload.seed = seedVal;
    const outVal = (outEl.value || '').trim();
    if (outVal) payload.output_path = outVal;
    if (presetSel.value) payload.preset = presetSel.value;

    busy = true;
    statusEl.textContent = PDC.t('gui.image.generating', null, 'Generating image\u2026');
    statusEl.className = 'img-gen-status muted small-text';
    const genBtn = modal.box && modal.box.querySelector('.modal-foot button.primary');
    if (genBtn) genBtn.disabled = true;

    PDC.api('/api/image/generate', payload).then((j) => {
      busy = false;
      if (genBtn) genBtn.disabled = false;
      if (!j.ok) {
        statusEl.textContent = j.detail || PDC.t('gui.image.failed', null, 'Image generation failed.');
        statusEl.className = 'img-gen-status err small-text';
        return;
      }
      lastRelPath = j.rel_path || j.path || '';
      const dims = (j.width && j.height) ? (j.width + '\u00d7' + j.height) : '';
      const lat = j.elapsed_s != null ? (Number(j.elapsed_s).toFixed(2) + 's') : '';
      const bits = [lastRelPath, dims, lat, j.model || ''].filter(Boolean);
      metaText.textContent = bits.join(' \u00B7 ');
      const bust = (j.url.indexOf('?') >= 0 ? '&' : '?') + '_t=' + Date.now();
      lastImageSrc = j.url + bust;
      previewImg.src = lastImageSrc;
      paintPreview();
      previewWrap.hidden = false;
      let doneText = PDC.t('gui.image.done', { path: lastRelPath }, 'Saved to ' + lastRelPath);
      if (j.vram_handoff) doneText += ' \u00B7 ' + j.vram_handoff;
      statusEl.textContent = doneText;
      statusEl.className = 'img-gen-status ok small-text';
      refreshState();
    }).catch(() => {
      busy = false;
      if (genBtn) genBtn.disabled = false;
      statusEl.textContent = PDC.t('errors.connection_failed', null, 'Could not reach the server.');
      statusEl.className = 'img-gen-status err small-text';
    });
    return false;
  };

  const modal = PDC.modal(
    PDC.t('gui.image.dialog_title', null, '\uD83C\uDFA8 Generate Image'),
    body,
    [
      { label: PDC.t('common.close', null, 'Close') },
      { label: PDC.t('gui.image.generate_btn', null, 'Generate'), primary: true, stay: true, onclick: doGenerate },
    ],
    { wide: true },
  );
  setTimeout(() => { promptEl.focus(); }, 30);
  return modal;
}

// ------------------------------------------------------------------ project dialogs ---
function _needRoot() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return false; }
  return true;
}
function _bytesText(n) {
  n = Number(n || 0);
  return n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB'
    : n >= 1024 ? (n / 1024).toFixed(1) + ' KB' : n + ' B';
}

// Project memory (`.pedacito/memory.md`) plus the auto-learned repair lessons
// in `micro_facts.json`. Adding and forgetting are the same operations the CLI
// exposes; deleting a lesson only removes that one ledger row.
function memoryDialog() {
  // Memory is workspace-backed: with no project open the server reads and
  // writes the persistent scratchpad instead of refusing.
  const body = h('div', {});
  const list = h('div', {});
  const note = h('div', { class: 'muted small-text' });
  const text = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'a fact about this repo, e.g. tests run with pytest -q' });
  const scope = h('select', {}, [
    h('option', { value: 'project', text: 'this project' }),
    h('option', { value: 'global', text: 'all projects' })]);
  const add = h('button', { class: 'primary', text: 'Remember', onclick: () => {
    const t = (text.value || '').trim();
    if (!t) { PDC.toast('Type a fact first.', true); return; }
    PDC.api('/api/memory', { action: 'add', text: t, scope: scope.value }).then((j) => {
      if (!j.ok && !j.stored) PDC.toast(j.detail || 'not stored', true);
      else PDC.toast('Remembered.');
      text.value = '';
      paint(j);
    });
  } });
  function facts(rows) {
    const box = h('div', {});
    if (!rows.length) { box.appendChild(h('div', { class: 'tip', text: 'No remembered facts yet.' })); return box; }
    rows.forEach((e) => {
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: e.scope + '/' + e.category }),
        h('span', { class: 'grow', text: e.text }),
        h('button', { class: 'ghost small danger', text: 'Forget', onclick: () => {
          PDC.api('/api/memory', { action: 'forget', text: e.text, scope: e.scope })
            .then((j) => { PDC.toast('Forgot ' + (j.forgot || 0) + ' fact(s).'); paint(j); });
        } })));
    });
    return box;
  }
  function lessons(rows, label) {
    const box = h('div', {});
    if (!rows.length) return box;
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin-top:8px', text: label }));
    rows.forEach((l) => {
      const id = l.lesson_id || '';
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: l.kind || 'lesson' }),
        h('span', { class: 'grow', text: l.text || '' }),
        id ? h('button', { class: 'ghost small danger', text: 'Delete', onclick: () => {
          PDC.api('/api/memory', { action: 'forget_lesson', id: id })
            .then((j) => { PDC.toast('Lesson deleted.'); paint(j); });
        } }) : null));
    });
    return box;
  }
  function paint(j) {
    PDC.clear(list);
    if (!j || !j.ok) { note.textContent = (j && j.detail) || 'Could not load project memory.'; return; }
    list.appendChild(h('b', { text: 'Remembered facts' }));
    list.appendChild(facts(j.entries || []));
    list.appendChild(h('b', { text: 'Auto-learned repair lessons', style: 'display:block;margin-top:12px' }));
    list.appendChild(h('div', { class: 'muted small-text',
      text: 'Distilled from broken -> fixed runs. Hints, not truth; delete one that no longer applies.' }));
    list.appendChild(lessons(j.lessons || [], 'Live lessons'));
    list.appendChild(lessons(j.promoted || [], 'Promoted into path-scoped rules'));
    list.appendChild(lessons(j.retired || [], 'Retired (zero measured effect)'));
    note.textContent = j.project_file || '';
  }
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:10px' },
    text, scope, add));
  body.appendChild(note);
  body.appendChild(list);
  PDC.modal('Project memory & repo lessons', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/memory').then(paint, () => {
    note.textContent = 'The GUI server did not answer.';
  });
}

// Skills library & creator: browse the bundled starters plus user/project
// custom skills, preview which checklists a task would inject, and write new
// skills by hand or with a one-call model draft. The same operations as
// `pedacito skills list|show|add|draft|rm`.
function skillsDialog() {
  const body = h('div', {});
  const list = h('div', {});
  const detail = h('div', {});
  const editor = h('div', {});
  const note = h('div', { class: 'muted small-text' });
  const pinBox = h('div', {});
  let rows = [], matchNames = [];
  const filter = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'filter by name or description\u2026',
    oninput: () => paintList() });
  const task = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'type a task to preview which skills match (Enter)',
    onkeydown: (e) => { if (e.key === 'Enter') previewMatches(); } });
  const newBtn = h('button', { class: 'primary', text: '+ New Custom Skill',
    onclick: () => openEditor(null) });

  // Manual injection: a pinned skill rides the same request-level `pinned`
  // list as @file/@symbol picks, so the server's existing pinned-context
  // block receives its full checklist body.
  function skillRef(name) { return 'skill:' + name; }
  function isSkillPinned(name) {
    return S.pinned.some((p) => p.insert === skillRef(name));
  }
  function pinSkill(r) {
    if (!isSkillPinned(r.name)) {
      S.pinned.push({ kind: 'skill', label: r.name, insert: skillRef(r.name),
        skillName: r.name,
        detail: (r.scope || 'skill') + ' skill: ' + (r.description || '') });
    }
    emit();
    paintPins();
    paintList();
    PDC.toast('Skill \u201c' + r.name + '\u201d will be injected into the next task.');
  }
  function unpinSkill(name) {
    S.pinned = S.pinned.filter((p) => p.insert !== skillRef(name));
    emit();
    paintPins();
    paintList();
    PDC.toast('Removed \u201c' + name + '\u201d from the next task.');
  }
  function paintPins() {
    PDC.clear(pinBox);
    const pins = S.pinned.filter((p) => String(p.insert || '').indexOf('skill:') === 0);
    if (!pins.length) return;
    const box = h('div', { class: 'note-box', style: 'margin:6px 0' },
      h('div', { class: 'row' },
        h('b', { text: 'Pinned for the next task' }),
        h('span', { class: 'grow muted small-text',
          text: 'full checklist body, injected through the pinned-context block' }),
        h('button', { class: 'ghost small', text: 'Clear skills', onclick: () => {
          S.pinned = S.pinned.filter((p) => String(p.insert || '').indexOf('skill:') !== 0);
          emit(); paintPins(); paintList();
        } })));
    pins.forEach((p) => {
      const name = p.skillName || p.label;
      const row = rows.find((x) => x.name === name) || {};
      const chars = (row.body || '').length;
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: row.scope || 'skill' }),
        h('b', { text: name }),
        h('span', { class: 'grow muted',
          text: (row.description || '') + (chars ? ' \u00b7 ' + chars + ' chars' : '') }),
        h('button', { class: 'ghost small danger', text: 'Remove',
          onclick: () => unpinSkill(name) })));
    });
    pinBox.appendChild(box);
  }

  function previewMatches() {
    const t = (task.value || '').trim();
    if (!t) { matchNames = []; note.textContent = ''; paintList(); return; }
    PDC.api('/api/skills?task=' + encodeURIComponent(t)).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not preview matches', true); return; }
      matchNames = (j.matches || []).map((m) => m.name);
      note.textContent = matchNames.length
        ? 'This task injects: ' + matchNames.join(', ')
          + ' (top 2 matches, \u22641,200 chars of checklist).'
        : 'No skill triggers match this task.';
      paintList();
    });
  }

  function paintList() {
    PDC.clear(list);
    const needle = (filter.value || '').trim().toLowerCase();
    const shown = rows.filter((r) => !needle
      || r.name.indexOf(needle) >= 0
      || (r.description || '').toLowerCase().indexOf(needle) >= 0);
    if (!shown.length) {
      list.appendChild(h('div', { class: 'tip', text: 'No skills match the filter.' }));
      return;
    }
    shown.forEach((r) => {
      const matched = matchNames.indexOf(r.name) >= 0;
      const custom = r.scope !== 'bundled';
      const pinned = isSkillPinned(r.name);
      list.appendChild(h('div', { class: 'row small-text', style: 'padding:3px 0;cursor:pointer',
        onclick: () => showDetail(r) },
        h('span', { class: 'tag' + (matched ? ' act' : ''), text: r.scope }),
        h('b', { text: r.name, style: 'min-width:200px' }),
        matched ? h('span', { class: 'tag act', text: 'matches task' }) : null,
        h('span', { class: 'grow muted', text: r.description }),
        h('button', { class: pinned ? 'ghost small' : 'primary small',
          text: pinned ? 'Pinned for next task' : 'Use in next task',
          onclick: (e) => {
            e.stopPropagation();
            if (pinned) unpinSkill(r.name); else pinSkill(r);
          } }),
        custom ? h('button', { class: 'ghost small', text: 'Edit', onclick: (e) => {
          e.stopPropagation(); openEditor(r);
        } }) : null,
        custom ? h('button', { class: 'ghost small danger', text: 'Delete', onclick: (e) => {
          e.stopPropagation();
          PDC.confirm('Delete the ' + r.scope + ' skill \u201c' + r.name + '\u201d?', 'Delete', true).then((ok) => {
            if (!ok) return;
            PDC.api('/api/skills/delete', { name: r.name, scope: r.scope }).then((j) => {
              if (!j.ok) { PDC.toast(j.detail || 'could not delete', true); return; }
              PDC.toast('Skill deleted.');
              rows = j.skills || []; paintList(); PDC.clear(detail);
            });
          });
        } }) : null));
    });
  }

  function showDetail(r) {
    PDC.clear(detail);
    const pinned = isSkillPinned(r.name);
    detail.appendChild(h('div', { class: 'note-box', style: 'margin-top:10px' },
      h('div', { class: 'row' },
        h('b', { text: r.name }),
        h('span', { class: 'tag', text: r.scope }),
        h('span', { class: 'muted small-text grow', text: r.source || '' }),
        h('button', { class: pinned ? 'ghost small' : 'primary small',
          text: pinned ? 'Pinned for next task' : 'Use in next task',
          onclick: () => { if (pinned) unpinSkill(r.name); else pinSkill(r); } })),
      h('div', { class: 'small-text', style: 'margin:4px 0',
        text: 'triggers: ' + ((r.triggers || []).join(', ') || '(none)') }),
      h('pre', { class: 'diffwrap', style: 'max-height:26vh;overflow:auto;margin:0;white-space:pre-wrap',
        text: r.body || '' })));
  }

  // -- the custom-skill editor (new or editing an existing custom skill) ----
  const nameInp = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'slug, e.g. alpine-dark-mode' });
  const descInp = h('input', { type: 'text', class: 'grow',
    placeholder: 'one line: when to use this skill (also the draft prompt)' });
  const trigInp = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'comma-separated keywords, e.g. alpine, dark mode, toggle' });
  const bodyInp = h('textarea', { rows: 7, spellcheck: false, style: 'width:100%',
    placeholder: 'the numbered checklist the model follows (prompt text, never executed)' });
  const draftBtn = h('button', { text: '\u2726 Auto-Draft from Description', onclick: () => {
    const prompt = (descInp.value || '').trim();
    if (!prompt) { PDC.toast('Describe what the skill should teach first.', true); return; }
    draftBtn.disabled = true; draftBtn.textContent = '\u2726 Drafting\u2026';
    PDC.api('/api/skills/draft', { prompt: prompt }).then((j) => {
      draftBtn.disabled = false; draftBtn.textContent = '\u2726 Auto-Draft from Description';
      if (!j.ok) { PDC.toast(j.detail || 'draft failed', true); return; }
      const d = j.draft || {};
      if (!nameInp.value.trim()) nameInp.value = d.name || '';
      descInp.value = d.description || descInp.value;
      trigInp.value = (d.triggers || []).join(', ');
      bodyInp.value = d.body || '';
      PDC.toast('Draft ready \u2014 review it, then save.');
    }, () => {
      draftBtn.disabled = false; draftBtn.textContent = '\u2726 Auto-Draft from Description';
      PDC.toast('The GUI server did not answer.', true);
    });
  } });
  function save(scope) {
    const payload = { name: nameInp.value.trim(), description: descInp.value.trim(),
      triggers: trigInp.value, body: bodyInp.value, scope: scope };
    if (!payload.name) { PDC.toast('Give the skill a slug name.', true); return; }
    PDC.api('/api/skills', payload).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not save', true); return; }
      PDC.toast('Saved \u201c' + payload.name + '\u201d to the ' + scope + ' library.');
      rows = j.skills || []; paintList(); PDC.clear(editor);
    });
  }
  function openEditor(r) {
    PDC.clear(editor);
    nameInp.value = r ? r.name : '';
    descInp.value = r ? r.description : '';
    trigInp.value = r ? (r.triggers || []).join(', ') : '';
    bodyInp.value = r ? r.body : '';
    editor.appendChild(h('div', { class: 'note-box', style: 'margin-top:10px' },
      h('b', { text: r ? 'Edit skill: ' + r.name : 'New custom skill' }),
      h('div', { class: 'form', style: 'margin-top:6px' },
        h('label', { text: 'Name (slug)' }), nameInp,
        h('label', { text: 'Description' }), descInp,
        h('label', { text: 'Triggers' }), trigInp,
        h('label', { text: 'Checklist body' }), bodyInp),
      h('div', { class: 'row', style: 'margin-top:8px' },
        draftBtn,
        h('span', { class: 'grow' }),
        h('button', { text: 'Cancel', onclick: () => PDC.clear(editor) }),
        h('button', { class: 'primary', text: 'Save to Project',
          title: S.status.root ? '' : 'No project open: saves into the scratchpad project',
          onclick: () => save('project') }),
        h('button', { class: 'primary', text: 'Save to Global', onclick: () => save('user') }))));
    nameInp.focus();
  }

  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, filter, newBtn));
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' },
    task, h('button', { text: 'Preview matches', onclick: previewMatches })));
  body.appendChild(note);
  body.appendChild(pinBox);
  body.appendChild(list);
  body.appendChild(detail);
  body.appendChild(editor);
  paintPins();
  PDC.modal('Skills library & creator', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/skills').then((j) => {
    if (!j.ok) { note.textContent = j.detail || 'Could not load the skills library.'; return; }
    rows = j.skills || [];
    paintList();
    paintPins();
  }, () => { note.textContent = 'The GUI server did not answer.'; });
}
PDC.skillsDialog = skillsDialog;

// Session consolidation: distil the transcript into a handoff checkpoint and
// restart the chat from it, so the next turn starts with a small prompt. The
// server resets the transcript and the Context Meter follows immediately.
function consolidateSession() {
  if (job()) { PDC.toast('Stop the running job first.', true); return; }
  PDC.confirm('Consolidate this session?\n\nThe transcript is distilled into a short handoff checkpoint (.pedacito/consolidated_session.md) and the chat restarts from that handoff alone, so the next turn uses far fewer context tokens.',
    'Consolidate').then((ok) => {
    if (!ok) return;
    PDC.api('/api/session/consolidate', {}).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not consolidate', true); return; }
      PDC.toast('Consolidated: ~' + PDC.fmtInt(j.before_tokens) + ' \u2192 ~'
        + PDC.fmtInt(j.after_tokens) + ' tokens.');
      if (j.status) applyStatus(j.status);
    }, () => PDC.toast('The GUI server did not answer.', true));
  });
}
PDC.consolidateSession = consolidateSession;

// Background dev servers: the `.pedacito/procs/` registry, with a live log
// tail and a Stop button, and the same start form `pedacito serve` uses.
// Background servers, model-server lifecycle, and live VRAM/RAM telemetry.
// The chip reads the shared S.memory store: a fast hardware-only poll (3 s),
// SSE pushes during runs, and the dialog's actions all feed it -- no manual
// page refresh needed. The slow 15 s registry poll keeps profile availability.


// ---- Agent View (WP-4202B): live daemon / background sessions --------------
// Polls GET /api/agents while the dialog is open (the poll stops on close).
// The server already redacted session text; here every field still reaches the
// page only through text nodes (h() / textContent), never innerHTML.

// "Why did this fail?": the read-only autopsy of the last run. The server
// classifies it from typed events only; an unknown category means no evidence.
function autopsyDialog() {
  if (!_needRoot()) return;
  const out = h('div', { class: 'note-box', style: 'margin-top:10px' });
  const lines = h('pre', { class: 'diffwrap', style: 'max-height:40vh;overflow:auto;margin:8px 0 0' });
  PDC.api('/api/autopsy').then((j) => {
    if (!j.ok) { out.textContent = j.detail || 'The autopsy could not run.'; return; }
    out.textContent = j.label + (j.incomplete ? ' \u2014 ' + PDC.t('gui.autopsy.incomplete', null, 'the run log is incomplete') : '');
    lines.textContent = (j.evidence_lines || []).join('\n') || PDC.t('gui.autopsy.no_evidence', null, 'No typed evidence was recorded for the last run.');
    if ((j.next_labels || []).length) lines.textContent += '\n\n' + j.next_labels.map((s) => '- ' + s).join('\n');
  }, () => { out.textContent = 'The GUI server did not answer.'; });
  PDC.modal('Why did this fail?', h('div', {},
    h('p', { class: 'small-text', text: PDC.t('gui.autopsy.intro', null, 'Classified from the last run\u2019s recorded events. Nothing is re-run and no model is asked.') }),
    out, lines), [
    { label: PDC.t('gui.menu.debug_report', null, 'Debug Report\u2026'), onclick: (close) => { close(); debugReportDialog(); return false; } },
    { label: 'Close' },
  ], { wide: true });
}

// "Debug Report": the shareable, redacted report `pdc debug-report` writes. The
// server builds it locally and this page shows it as plain text only
// (textContent). Strictly manual share: Copy and Save are the only exits; the
// report is never uploaded, and no GitHub or telemetry call is made.
function debugReportDialog() {
  if (!_needRoot()) return;
  let markdown = '';
  let filename = 'pedacito-debug-report.md';
  let seq = 0;
  const useModel = h('input', { type: 'checkbox', checked: true });
  const status = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
  const out = h('pre', { class: 'diffwrap', style: 'max-height:52vh;overflow:auto;margin:8px 0 0' });
  function generate() {
    const mine = ++seq;
    status.textContent = PDC.t('gui.debug_report.generating', null, 'Generating\u2026');
    PDC.api('/api/debug-report', { use_model: useModel.checked }).then((j) => {
      if (mine !== seq) return;
      if (!j.ok) { status.textContent = j.detail || PDC.t('gui.debug_report.failed', null, 'The debug report could not be generated.'); return; }
      markdown = j.markdown || '';
      filename = j.filename || filename;
      out.textContent = markdown;
      const st = j.redaction_stats || {};
      status.textContent = PDC.t('gui.debug_report.status', {
        model: j.model_status || 'skipped',
        redacted: st.redacted || 0,
        masked: st.masked || 0,
        home_paths: st.home_paths || 0,
        usernames: st.usernames || 0,
        headers: st.headers || 0,
      }, 'model: {model}');
    }, () => { if (mine === seq) status.textContent = PDC.t('gui.debug_report.no_server', null, 'The GUI server did not answer.'); });
  }
  function copy() {
    if (!markdown) return false;
    copyText(markdown);
    return false;
  }
  function save() {
    if (!markdown) return false;
    const url = URL.createObjectURL(new Blob([markdown], { type: 'text/markdown;charset=utf-8' }));
    const link = h('a', { href: url, download: filename, style: 'display:none' });
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return false;
  }
  const body = h('div', {},
    h('div', { class: 'note-box small-text', text: PDC.t('gui.debug_report.privacy', null, 'Redacted locally. Nothing is sent automatically: review the report, then share it yourself.') }),
    h('div', { class: 'row', style: 'margin:8px 0;gap:10px;flex-wrap:wrap;align-items:center' },
      h('label', { class: 'small-text', style: 'display:flex;gap:6px;align-items:center' }, useModel,
        h('span', { text: PDC.t('gui.debug_report.include_model', null, 'Include model diagnosis (uses active model)') })),
      h('button', { class: 'small', text: PDC.t('gui.debug_report.regenerate', null, 'Regenerate'), onclick: generate })),
    status, out);
  PDC.modal(PDC.t('gui.debug_report.title', null, 'Debug Report'), body, [
    { label: PDC.t('gui.debug_report.copy', null, 'Copy Markdown'), stay: true, onclick: copy },
    { label: PDC.t('gui.debug_report.save', null, 'Save .md'), stay: true, onclick: save },
    { label: PDC.t('gui.debug_report.close', null, 'Close') },
  ], { wide: true });
  generate();
}
PDC.openDebugReport = debugReportDialog;

// On-demand project checks: diagnose (linter/typecheck), webcheck (static web
// contracts) and domcheck (headless DOM smoke). The server runs the check
// synchronously and returns its report.
function checksDialog() {
  if (!_needRoot()) return;
  const out = h('pre', { class: 'diffwrap', style: 'max-height:52vh;overflow:auto;margin:8px 0 0' });
  const status = h('div', { class: 'muted small-text' });
  const buttons = h('div', { class: 'row', style: 'margin-bottom:8px' });
  const kinds = [
    ['diagnose', 'Linter / Typecheck (diagnose)', 'Runs the project\u2019s own ruff/pyflakes/mypy/tsc/cargo/... checks.'],
    ['webcheck', 'Static Web Contracts (webcheck)', 'Missing <script src> targets, DOM ids, ESM behind classic scripts, undeclared imports.'],
    ['domcheck', 'Headless DOM Smoke Check (domcheck)', 'Loads the entry page in headless Chromium and proves the module graph mounts (needs Playwright).'],
  ];
  function run(kind, label) {
    status.textContent = 'Running ' + label + '\u2026';
    out.textContent = '';
    PDC.api('/api/project/check', { kind: kind }).then((j) => {
      if (!j.ok) { status.textContent = j.detail || 'the check could not run'; return; }
      status.textContent = (j.passed ? '\u2713 PASS' : '\u2717 findings') + ' \u2014 ' + kind
        + (j.count !== undefined ? ' (' + j.count + ' finding(s))' : '');
      out.textContent = j.report || '(no output)';
      PDC.refreshState();
    }, () => { status.textContent = 'The GUI server did not answer.'; });
  }
  kinds.forEach((k) => {
    buttons.appendChild(h('button', { class: 'small', text: k[1], title: k[2],
      onclick: () => run(k[0], k[1]) }));
  });
  PDC.modal('Run project checks', h('div', {}, buttons, status, out),
    [{ label: 'Close' }], { wide: true });
}

// Retention for sessions, backups, events and log.txt (same as `pedacito prune`).
function pruneDialog() {
  // Workspace-backed: prunes the scratchpad when no project is open.
  const sessions = h('input', { type: 'number', min: 0, placeholder: 'keep newest N' });
  const backups = h('input', { type: 'number', min: 0, placeholder: 'keep newest N' });
  const out = h('div', { class: 'note-box', style: 'margin-top:10px' });
  const m = PDC.modal('Prune old sessions/backups', h('div', {},
    h('p', { class: 'small-text', text: 'Blank means the config\u2019s keep_sessions / keep_backups value (0 leaves that kind alone). Backups are the undo path: only the oldest beyond the limit go.' }),
    h('div', { class: 'row' },
      h('label', { text: 'Keep sessions' }), sessions,
      h('label', { text: 'Keep backups' }), backups),
    out), [
    { label: 'Cancel' },
    { label: 'Preview', onclick: () => {
      PDC.api('/api/project/prune', { keep_sessions: sessions.value || undefined,
        keep_backups: backups.value || undefined, dry_run: true })
        .then((j) => { out.className = 'note-box'; out.textContent = j.ok ? j.summary : (j.detail || 'failed'); });
      return false;
    } },
    { label: 'Prune', danger: true, onclick: () => {
      PDC.api('/api/project/prune', { keep_sessions: sessions.value || undefined,
        keep_backups: backups.value || undefined })
        .then((j) => {
          out.className = 'note-box';
          out.textContent = j.ok ? j.summary : (j.detail || 'failed');
          if (j.ok) { PDC.toast(j.summary); refreshState(); }
        });
      return false;
    } }], { wide: true });
  return m;
}

// `pedacito reset` from the GUI: preview first (files/KB and servers that would
// stop), then execute with the authored-state checkboxes.
function resetDialog() {
  // Workspace-backed: resets the scratchpad's .pedacito/ state when no
  // project is open.
  const keepMemory = h('input', { type: 'checkbox', checked: true });
  const keepConfig = h('input', { type: 'checkbox', checked: true });
  const reindex = h('input', { type: 'checkbox', checked: false });
  const out = h('div', { class: 'note-box', style: 'margin-top:10px' });
  const confirm = h('input', { type: 'checkbox' });
  const body = h('div', {},
    h('p', { class: 'small-text', text: 'Deletes this project\u2019s .pedacito/ runtime state (index, sessions, consolidated handoff, backups, events, memory unless kept, generated rules without the authored checkbox) and the auto-plan file (PLAN.md). Source code and .pedacito.toml are never touched. Running background servers are stopped first.' }),
    h('div', { class: 'form' },
      h('label', { class: 'chk' }, keepMemory, ' Keep remembered facts (memory.md)'),
      h('label', { class: 'chk' }, keepConfig, ' Keep authored rules, skills & prompts'),
      h('label', { class: 'chk' }, reindex, ' Rebuild the static index after reset'),
      h('label', { class: 'chk' }, confirm, ' I understand the index and backups will be removed')),
    out);
  const options = () => ({ keep_memory: keepMemory.checked,
                           keep_config: keepConfig.checked,
                           reindex: reindex.checked });
  const show = (j, dry) => {
    if (!j.ok) { out.className = 'note-box err'; out.textContent = j.detail || 'reset failed'; return; }
    out.className = 'note-box';
    PDC.clear(out);
    out.appendChild(h('b', { text: dry ? 'Preview (nothing deleted)' : 'Reset complete' }));
    out.appendChild(h('div', { class: 'small-text',
      text: (j.files || 0) + ' file(s), ' + _bytesText(j.bytes)
        + ' under .pedacito/ ' + (dry ? 'would be cleared.' : 'were cleared.') }));
    if ((j.running || []).length) {
      out.appendChild(h('div', { class: 'small-text',
        text: (dry ? 'Would stop' : 'Stopped') + ' background server(s): '
          + (dry ? j.running : j.stopped).join(', ') }));
    }
    out.appendChild(h('div', { class: 'small-text',
      text: 'Kept: ' + ((j.kept || []).join(', ') || '(nothing)') }));
    out.appendChild(h('div', { class: 'small-text',
      text: 'Removed: ' + ((j.removed || []).join(', ') || '(nothing)') }));
    if (j.plan_file && j.plan_removed) {
      out.appendChild(h('div', { class: 'small-text',
        text: (dry ? 'Would remove' : 'Removed') + ' plan file: ' + j.plan_file }));
    }
    if (j.reindex_started) out.appendChild(h('div', { class: 'small-text', text: 'Index rebuild started.' }));
  };
  PDC.modal('Reset project state', body, [
    { label: 'Cancel' },
    { label: 'Preview (Dry Run)', onclick: () => {
      PDC.api('/api/project/reset', { ...options(), dry_run: true })
        .then((j) => show(j, true));
      return false;
    } },
    { label: 'Reset State', danger: true, onclick: () => {
      if (!confirm.checked) { PDC.toast('Tick the confirmation first.', true); return false; }
      PDC.api('/api/project/reset', options()).then((j) => {
        show(j, false);
        if (j.ok) { PDC.toast(j.summary || 'Project state reset.'); refreshState(); }
      });
      return false;
    } }], { wide: true });
}


// ------------------------------------------------------------------ layout ----
function setVar(name, px) { document.documentElement.style.setProperty(name, px + 'px'); }
function startDrag(e, onMove) {
  e.preventDefault();
  const move = (ev) => onMove(ev);
  const up = () => {
    document.body.style.userSelect = '';
    document.removeEventListener('mousemove', move);
    document.removeEventListener('mouseup', up);
    saveLayout();
  };
  document.body.style.userSelect = 'none';
  document.addEventListener('mousemove', move);
  document.addEventListener('mouseup', up);
}
function saveLayout() {
  const cs = getComputedStyle(document.documentElement);
  try {
    localStorage.setItem('pedacito_layout', JSON.stringify({
      left: parseInt(cs.getPropertyValue('--left')) || 460,
      right: parseInt(cs.getPropertyValue('--right')) || 340,
      term: parseInt(cs.getPropertyValue('--term-h')) || 220 }));
  } catch (e) {}
}
function dragChat(appRef) {
  return (e) => startDrag(e, (ev) => {
    const r = appRef.current.getBoundingClientRect();
    setVar('--left', Math.max(300, Math.min(ev.clientX - r.left, r.width - 340)));
  });
}
function dragRight(appRef) {
  return (e) => startDrag(e, (ev) => {
    const r = appRef.current.getBoundingClientRect();
    setVar('--right', Math.max(240, Math.min(r.right - ev.clientX, 620)));
  });
}
function dragTerm(paneRef) {
  return (e) => startDrag(e, (ev) => {
    const r = paneRef.current.getBoundingClientRect();
    setVar('--term-h', Math.max(60, Math.min(r.bottom - ev.clientY, r.height - 120)));
  });
}
// Composer splitter: the prompt textarea's height is the `--composer-h` CSS
// variable (app.css default 110px, restored before first paint by theme.js),
// clamped between 64px and 65% of the viewport so the bottom buttons always
// stay on screen. Dragging trades height with the chat transcript above; the
// final size persists under its own key, double-click toggles 320/96, and a
// fresh refined spec auto-expands a too-small composer so it can be read.
let composerH = 110;
try {
  const stored = parseInt(localStorage.getItem('pedacito_composer_height') || '', 10);
  if (stored) composerH = stored;
} catch (e) {}
function clampComposerH(px) {
  return Math.max(64, Math.min(Math.round(px), Math.round(window.innerHeight * 0.65)));
}
function setComposerH(px, save) {
  composerH = clampComposerH(px);
  setVar('--composer-h', composerH);
  const el = $('input');
  if (el) el.style.height = '';        // a native resize grip must not win
  if (save) {
    try { localStorage.setItem('pedacito_composer_height', String(composerH)); } catch (e) {}
  }
}
function composerHeightNow() {
  const el = $('input');
  return (el && el.offsetHeight) || composerH;
}
function dragComposer(e) {
  e.preventDefault();
  const el = e.currentTarget;
  const start = composerHeightNow(), y0 = e.clientY;
  const move = (ev) => {
    el.classList.add('dragging');
    setComposerH(start + (y0 - ev.clientY));       // up = taller
  };
  const up = () => {
    el.classList.remove('dragging');
    document.body.style.userSelect = '';
    document.removeEventListener('mousemove', move);
    document.removeEventListener('mouseup', up);
    setComposerH(composerHeightNow(), true);       // keep the final height
  };
  document.body.style.userSelect = 'none';
  document.addEventListener('mousemove', move);
  document.addEventListener('mouseup', up);
}
function toggleComposer() {
  setComposerH(composerHeightNow() >= 200 ? 96 : 320, true);
}
function setView(v) {
  S.ui.view = v;
  document.body.dataset.view = v;
  emit();
}

// =============================================================== components ===

function ProfileSelect(props) {           // header dropdown; uncontrolled
  const s = S.status;
  const peek = props.peek;
  const profiles = peek ? peek.profiles : (s.profiles || []);
  const defName = peek ? peek.default : s.default_profile;
  const active = S.ui.pendingProfile !== null ? S.ui.pendingProfile
    : (s.profile && s.profile !== defName ? s.profile : '');
  // Peek lists another folder's profiles, which the current server map does
  // not describe, so the annotations only apply to the open config.
  const availability = peek ? {} : (S.profile_availability || {});
  const optionFor = (p) => {
    const model = (s.profile_models || {})[p] || '';
    const isImg = !!((s.calibration || {})[p] || {}).is_image_model;
    const label = p + (model ? ' \u00B7 ' + model : '') + (isImg ? ' \u00B7 \uD83C\uDFA8 image' : '');
    const state = availability[p] || 'unknown';
    if (state === 'unavailable') return {
      label: label + ' \u00B7 unavailable', disabled: true,
      title: 'model ' + (model || '?') + ' was not found on its server \u2014 '
        + 'it may have been deleted; update the profile in Settings' };
    if (state === 'offline') return {
      label: label + ' \u00B7 server offline', disabled: true,
      title: 'the model server is not reachable \u2014 start it; this profile '
        + 'becomes selectable again after the next telemetry poll' };
    return { label: label, disabled: false, title: '' };
  };
  const ref = useRef(null);
  useEffect(() => {                       // sync only when it truly differs,
    const el = ref.current;                // and never while it is open/focused
    if (el && el.value !== active && document.activeElement !== el) el.value = active;
  }, [active, profiles.join(',')]);
  return html`
    <select id="profile" ref=${ref} title="active model profile -- switch it any time"
            disabled=${!!props.busy && !!s.root}
            onchange=${(e) => props.onChange(e.target.value)}>
      <option value="">(default${defName ? ': ' + defName : ''})</option>
      ${profiles.map((p) => {
        const o = optionFor(p);
        return html`<option key=${p} value=${p} disabled=${o.disabled}
                            title=${o.title}>${o.label}</option>`;
      })}
    </select>`;
}

// ------------------------------------------------- calibration & telemetry ---
// The toolbar badge for the active profile's model card: green when fresh,
// amber when stale, muted when absent, cloud for hosted APIs (which never
// calibrate). Clicking opens Settings -> Model discovery, where the
// Calibrate buttons live.

// The live telemetry footer: context window fill, last turn and session
// tokens, generation speed, KV cache hit, folds, and who is answering.
// Click it to unfold the drawer with the full breakdown.
// Live LLM heartbeat: while a request is in flight the server reports
// llm_call = {provider, model, phase, started}; a pulsing dot plus a 1s JS
// timer shows who is thinking and for how long ("🧠 DeepSeek (deepseek-
// reasoner) is thinking & generating... (24s elapsed)"). The matching `call`
// event clears it, so it never outlives the request it describes.


function TopBar() {
  // Two dense rows: row 1 is the project side -- brand, a compact
  // path box, Browse/Recent/Open and the Project menu -- against the global
  // actions (Benchmarks, Settings, theme, Exit). Row 2 is a tinted status
  // strip that only reports: profile picker, model + thinking, index, usage
  // and the live engine phase. Everything that *does* something to the
  // project lives in the Project menu, so the strip never needs a resize.
  const s = S.status, j = job();
  const pathRef = useRef(null);
  useEffect(() => {                       // mirror the open project into the
    const el = pathRef.current;            // path box without stealing focus
    if (el && s.root && document.activeElement !== el && el.value !== s.root) el.value = s.root;
  }, [s.root]);
  const peekOn = S.peek && pathRef.current && pathRef.current.value.trim() &&
    pathRef.current.value.trim() !== s.root && !j;
  const indexed = s.indexed || s.has_index;
  const idxTitle = indexed
    ? (s.index_time ? 'indexed ' + new Date(s.index_time * 1000).toLocaleString()
                    : 'index present') + ' \u2014 Click to re-index project (Shift-click for a quick, no-summaries index)'
    : 'no index yet \u2014 Click to index the project (Shift-click for a quick, no-summaries index)';
  const open = () => openProject((pathRef.current && pathRef.current.value || '').trim(), S.ui.pendingProfile || '');
  const activeProf = s.profile || s.default_profile || '';
  const lw = s.lease_wait || null;
  const sessionProfiles = s.profiles || [];
  const activeCal = (s.calibration || {})[activeProf] || {};
  const activeHosted = !!activeCal.is_hosted;
  const activeImage = !!activeCal.is_image_model;
  const eng = s.engine || {};
  const teleVisible = Boolean((s.root && s.telemetry && s.telemetry.context_tokens) || s.job || (s.llm_call && s.llm_call.started));
  const phase = eng.phase || (j ? 'gather' : 'idle');
  const phaseName = {
    idle: PDC.t('gui.phase.idle', null, 'Idle'),
    gather: PDC.t('gui.phase.gather', null, 'Gathering'),
    edit: PDC.t('gui.phase.edit', null, 'Editing'),
    verify: PDC.t('gui.phase.verify', null, 'Verifying'),
    repair: PDC.t('gui.phase.repair', null, 'Repairing'),
    done: PDC.t('gui.phase.done', null, 'Done'),
  }[phase] || PDC.t('gui.phase.idle', null, 'Idle');
  return html`
    <header id="topbar">
      <div class="tb-row" id="tbRow1">
        <div class="brand">pe<span>da</span>cito</div>
        <div id="projectBar">
          <input type="text" id="path" ref=${pathRef} placeholder=${PDC.t('gui.project.path_ph', null, '/path/to/your/project')}
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => { S.peek = null; peeked = ''; peek(e.target.value.trim()); }}
                 onkeydown=${(e) => { if (e.key === 'Enter') open(); }} />
          <button id="browseBtn" title=${PDC.t('gui.browse_title', null, 'browse folders on this machine')}
                  onClick=${() => PDC.browse({ title: PDC.t('gui.browse_dialog_title', null, 'Choose a project folder'),
                    start: ((pathRef.current && pathRef.current.value) || s.root || '').replace(/[\\/][^\\/]*[\\/]$/, ''),
                    pickLabel: PDC.t('gui.browse_pick', null, 'Open this folder'),
                    onPick: (p) => { if (pathRef.current) pathRef.current.value = p; openProject(p, S.ui.pendingProfile || ''); } })}>${PDC.t('gui.browse', null, 'Browse\u2026')}</button>
          <${Menu} button=${html`<button id="recent" title=${PDC.t('gui.recent_title', null, 'projects you opened here before')}>${PDC.t('gui.recent', null, 'Recent')} \u25BE</button>`}>
            ${(s.recent || []).length ? (s.recent || []).map((r) => html`
              <button key=${r} class="menuitem ellip" title=${r}
                      onClick=${() => { if (pathRef.current) pathRef.current.value = r; openProject(r, ''); }}>${r}</button>`)
              : html`<button class="menuitem" disabled>${PDC.t('gui.recent_empty', null, 'no recent projects yet')}</button>`}
          <//>
          <button class="primary" id="openBtn" disabled=${!!j} onClick=${open}>${PDC.t('gui.open', null, 'Open')}</button>
          <button id="newProjectBtn" title=${PDC.t('gui.new_project_title', null, 'start a new project from a description')}
                  disabled=${!!j} onClick=${startNewProject}>+ ${PDC.t('gui.new', null, 'New')}</button>
          <${Menu} button=${html`<button id="projMenuBtn" title=${PDC.t('gui.project_menu_title', null, 'calibrate, index, restore and other project actions')}>${PDC.t('gui.project', null, 'Project')} \u25BE</button>`}>
            <${MenuItem} label=${PDC.t('gui.menu.new_project', null, 'New project\u2026')} disabled=${!!j} action=${startNewProject} />
            <${MenuItem} label=${PDC.t('gui.menu.generate_image', null, '\uD83C\uDFA8 Generate image\u2026')}
                       title=${PDC.t('gui.menu.generate_image_title', null, 'Generate an image with a configured image profile')}
                       action=${imageGenDialog} />
            <${MenuItem} label=${activeImage ? PDC.t('gui.menu.probe_image_active', null, 'Probe active image profile') : PDC.t('gui.menu.calibrate_active', null, 'Calibrate active profile')} disabled=${!!j || !activeProf || activeHosted}
                       title=${activeHosted ? PDC.t('gui.menu.calibrate_hosted_disabled', null, 'Calibration disabled for hosted models') : ''}
                       action=${() => calibrateProfile(activeProf)} />
             <${MenuItem} label=${PDC.t('gui.menu.calibrate_all', null, 'Calibrate Multiple\u2026')} disabled=${!!j}
                        title=${PDC.t('gui.menu.calibrate_all_title', null, 'Choose local profiles to calibrate (hosted models are skipped)')}
                       action=${calibrateAllProfiles} />
            <${MenuItem} label=${PDC.t('gui.menu.check_model', null, 'Check model (loads it)')} disabled=${!!j || !s.root} action=${checkModel} />
            <${MenuItem} label=${PDC.t('gui.menu.index_project', null, 'Index project (with summaries)')} disabled=${!!j || !s.root} action=${() => buildIndex(true)} />
            <${MenuItem} label=${PDC.t('gui.menu.quick_index', null, 'Quick index (no summaries)')} disabled=${!!j || !s.root} action=${() => buildIndex(false)} />
            <${MenuItem} label=${PDC.t('gui.menu.restore_backup', null, 'Restore from a backup\u2026')} disabled=${!!j || !(s.snapshots || []).length} action=${restoreDialog} />
            <${MenuItem} label=${PDC.t('gui.menu.checkpoints', null, 'Checkpoints / Undo\u2026')} disabled=${!s.root} action=${openCheckpointsDialog} />
            <${MenuItem} label=${PDC.t('gui.menu.git', null, 'Git: commit & pull request\u2026')} disabled=${!s.root} action=${openGitDialog}
                       title=${PDC.t('gui.menu.git_title', null, 'stage files, scan the staged diff for secrets and commit locally (no push)')} />
            <${MenuItem} label=${PDC.t('gui.menu.rename_symbol', null, 'Rename symbol\u2026')} disabled=${!!j || !s.root} action=${renameSymbolDialog} />
            <${MenuItem} label=${PDC.t('gui.menu.memory', null, 'Memory & repo lessons\u2026')} action=${memoryDialog}
                       title=${PDC.t('gui.menu.memory_title', null, 'scratchpad memory while no project is open')} />
            <${MenuItem} label=${PDC.t('gui.menu.skills', null, 'Skills library & creator\u2026')} action=${skillsDialog}
                       title=${PDC.t('gui.menu.skills_title', null, 'browse the built-in, user and project skills; write or auto-draft custom ones')} />
            <${MenuItem} label=${PDC.t('gui.menu.procs', null, 'Background servers\u2026')} action=${procsDialog}
                       title=${PDC.t('gui.menu.procs_title', null, 'servers live in the scratchpad while no project is open')} />
            <${MenuItem} label=${PDC.t('gui.menu.autopsy', null, 'Why did this fail?\u2026')} disabled=${!s.root} action=${autopsyDialog}
                        title=${PDC.t('gui.menu.autopsy_title', null, 'classify the last run from its recorded events; read-only, no model call')} />
            <${MenuItem} label=${PDC.t('gui.menu.debug_report', null, 'Debug Report\u2026')} disabled=${!s.root} action=${debugReportDialog}
                        title=${PDC.t('gui.menu.debug_report_title', null, 'a redacted, shareable report you copy or save yourself; nothing is sent')} />
             <${MenuItem} label=${PDC.t('gui.menu.checks', null, 'Run project checks\u2026')} disabled=${!s.root} action=${checksDialog} />
            <${MenuItem} label=${PDC.t('gui.menu.prune', null, 'Prune old sessions/backups\u2026')} action=${pruneDialog}
                       title=${PDC.t('gui.menu.prune_title', null, 'prunes the scratchpad while no project is open')} />
            <${MenuItem} label=${PDC.t('gui.menu.reset', null, 'Reset project state\u2026')} disabled=${!!j} action=${resetDialog}
                       title=${PDC.t('gui.menu.reset_title', null, 'resets the scratchpad state while no project is open')} />
            <${MenuItem} label=${PDC.t('gui.menu.consolidate', null, 'Consolidate session\u2026')} disabled=${!!j} action=${consolidateSession}
                       title=${PDC.t('gui.menu.consolidate_title', null, 'compact the transcript into a handoff checkpoint (also in the telemetry bar)')} />
            <${MenuItem} label=${PDC.t('gui.menu.provider_settings', null, 'Provider settings\u2026')} action=${() => callSettings()} />
            <${MenuItem} label=${PDC.t('gui.menu.clear_term', null, 'Clear terminal')} action=${clearTerm} />
            <${MenuItem} label=${PDC.t('gui.menu.clear_chat', null, 'Clear chat')} action=${() => PDC.api('/api/clear', {})} />
          <//>
        </div>
        <div id="topRight">
          <button id="gitBtn" title=${PDC.t('gui.git_title', null, 'guided git: stage, secret-scan and commit locally; draft a pull request (Pedacito never pushes)')}
                  disabled=${!s.root} onClick=${openGitDialog}>\u2387 ${PDC.t('gui.git', null, 'Git')}</button>
          <button id="checkpointsBtn" title=${PDC.t('gui.checkpoints_title', null, 'time-travel: inspect, diff, restore or branch from any checkpoint')}
                  disabled=${!s.root} onClick=${openCheckpointsDialog}>\u23F1 ${PDC.t('gui.checkpoints', null, 'Checkpoints / Undo')}</button>
          <button id="rulesBtn" title=${PDC.t('gui.rules_title', null, 'edit persistent project rules (.pedacito/rules.md) applied to every Task, Auto and Refine call')}
                  onClick=${openRulesDialog}>\uD83D\uDCDC ${PDC.t('gui.rules', null, 'Rules')}</button>
          <button id="serversBtn" title=${PDC.t('gui.servers_title', null, 'live VRAM/RAM and local model-server lifecycle')}
                  onClick=${() => serversDialog()}>${PDC.t('gui.servers', null, 'Servers')}</button>
          <button id="agentsBtn" title=${PDC.t('gui.agents_title', null, 'live view of background and daemon sessions: attach, steer, cancel, open diff')}
                  onClick=${() => agentsDialog()}>${PDC.t('gui.agents', null, 'Agents')}</button>
          <button id="benchBtn" title=${PDC.t('gui.benchmarks_title', null, 'run a diagnostic benchmark against a configured profile')} onClick=${() => openBenchmarks()}>\u25A6 ${PDC.t('gui.benchmarks', null, 'Benchmarks')}</button>
          <button id="arenaBtn" title=${PDC.t('gui.arena_title', null, 'compare two models on one prompt in isolated sandboxes, then apply the winner')}
                  disabled=${!s.root} onClick=${() => openArena()}>\u2694 ${PDC.t('gui.arena', null, 'Arena')}</button>
          <button id="settingsBtn" title=${PDC.t('gui.settings_title', null, 'profiles and settings')} onClick=${() => callSettings()}>\u2699 ${PDC.t('gui.settings', null, 'Settings')}</button>
          <button id="themeBtn" title=${PDC.t('gui.theme_title', null, 'theme manager and custom color editor')}
                  onClick=${() => openThemeManager()}>\uD83C\uDFA8 ${PDC.t('gui.theme', null, 'Theme')}</button>
          <label id="langSwitch" class="lang-switch" title=${LANG_LABELS[PDC.lang] || 'Language / Idioma'}>
            <select value=${PDC.lang}
                    aria-label="Language / Idioma"
                    onchange=${(e) => PDC.setLang(e.target.value, true)}>
              ${SUPPORTED_LANGS.map((code) => html`
                <option key=${code} value=${code} title=${LANG_LABELS[code] || code}>${LANG_CODES[code] || code}</option>`)}
            </select>
          </label>
          <button class="danger" id="exitBtn" title=${PDC.t('gui.exit_title', null, 'stop the pedacito gui server')}
                  onClick=${() => PDC.confirm(PDC.t('gui.exit_confirm', null, 'Stop the pedacito gui server? Run "pedacito gui" again to reopen it.'), PDC.t('gui.exit_stop', null, 'Stop server'), true).then((ok) => {
                    if (!ok) return;
                    PDC.api('/api/shutdown', {}).catch(() => {}).then(() => {
                      document.body.innerHTML = '<div style="padding:80px 20px;text-align:center;font:16px sans-serif;color:#8b91a0">' + PDC.t('gui.exit_stopped', null, 'pedacito gui has stopped. You can close this tab.') + '</div>';
                    });
                  })}>${PDC.t('gui.exit', null, 'Exit')}</button>
        </div>
      </div>
      <div class="tb-row" id="tbRow2">
        <label class="tb-label" for="profile">${PDC.t('gui.profile', null, 'Profile')}</label>
        <${ProfileSelect} busy=${j} peek=${peekOn ? S.peek : null}
                          onChange=${(name) => switchProfile(name)} />
        ${lw ? html`<span class="chip lease-wait" id="leaseWaitPill"
              title=${PDC.t('gui.lease_wait_title', null, 'This tab is queued behind another session\u2019s GPU lease.')}>
          <i class="dot busy"></i>
          <b>Queued: waiting for GPU lease held by ${lw.holder_session_id || lw.holder_model || 'another session'}</b>
        </span>` : null}
        ${sessionProfiles.length ? html`
          <label class="chip sess-profile" id="sessProfileChip"
                 title=${PDC.t('gui.session.profile_title', null, 'Per-session profile override: this tab runs its own profile without changing your saved config or other tabs.')}>
            <span class="muted small-text">Tab</span>
            <select value=${s.profile || ''} disabled=${!!j}
                    onchange=${(e) => switchSessionProfile(e.target.value)}>
              <option value="">(default)</option>
              ${sessionProfiles.map((p) => html`<option key=${p} value=${p}>${p}</option>`)}
            </select>
          </label>` : null}
        <span class="chip" id="modelChip"
              title=${(s.model_status || PDC.t('gui.model_check_title', null, 'click to check the model server')) + (s.base_url ? '\n' + s.base_url : '') + (s.context_tokens ? '\nwindow ' + PDC.fmtInt(s.context_tokens) + ' tokens (' + s.context_origin + ')' : '') + (s.auto_tune ? '\nauto-tune: timeout ' + Number(s.timeout || 0).toFixed(0) + 's, max_concurrency ' + (s.max_concurrency || 0) + '\ncontext: ' + ((s.tuning_sources || {}).context_tokens || s.context_origin || 'default') : '')}
              onClick=${() => { if (s.root && !j) checkModel(); }}>
          <i class=${'dot ' + (j ? 'busy' : s.model_ok === true ? 'ok' : s.model_ok === false ? 'bad' : 'idle')}></i>
          <b>${s.needs_setup ? PDC.t('gui.no_model', null, 'no model selected') : (s.model || (s.root ? '\u2014' : PDC.t('gui.no_model', null, 'no model selected')))}</b>
          ${s.model && !s.needs_setup ? html`<span class="tag ${s.disable_thinking ? '' : 'act'}"
            title=${s.disable_thinking ? PDC.t('gui.thinking_off_title', null, 'thinking is disabled for this profile (disable_thinking = true)')
                                       : PDC.t('gui.thinking_on_title', null, 'thinking is allowed (disable_thinking = false) \u2014 turn it off in Settings \u2192 Profiles')}>${s.disable_thinking ? PDC.t('gui.no_think', null, 'no-think') : PDC.t('gui.thinking', null, 'thinking')}</span>` : null}
        </span>
        <${HardwareBadge} />
        ${!S.statusLoaded ? html`<span class="chip" id="workspaceChip" aria-live="polite">
          <b>${PDC.t('gui.opening_workspace', null, 'Opening workspace\u2026')}</b>
        </span>` : !s.root ? html`<span class="chip" id="workspaceChip"
              title=${PDC.t('gui.scratchpad_title', null, 'Questions run on the selected profile in a scratchpad until you open or create a project')}>
          <b>${PDC.t('gui.scratchpad_label', null, s.workspace_label || 'Workspace: Scratchpad (no project open)')}</b>
        </span>` : null}
        <${CalibrationBadge} name=${activeProf} />
        ${s.scout_profile ? html`<span class="chip" id="scoutChip"
              title=${'Scout/architect split: lookup steps during gather run on profile \''
                + s.scout_profile + '\' (a fast model); planning, answers and edits stay on \''
                + (s.profile || 'active') + '\'. Click to change scout_profile.'}
              onClick=${() => callSettings({ tab: 'all', search: 'scout_profile' })}>
          <b>${PDC.t('gui.scout', null, 'Scout')}: ${s.scout_profile}</b>
        </span>` : null}
        ${eng.specialist && eng.specialist.profile ? html`<span class="chip" id="specialistChip"
              title=${'Specialist routed: profile \'' + eng.specialist.profile + '\' ('
                + (eng.specialist.model || '?') + ') for specialty \''
                + (eng.specialist.specialty || '?') + '\''}>
          <b>\u2726 ${eng.specialist.profile}</b>
          <span class="tag act">${eng.specialist.specialty}</span>
        </span>` : null}
        <div class="tb-right">
          <button class="chip" id="indexChip" title=${idxTitle} disabled=${!!j || !s.root}
                  onClick=${(e) => { if (s.root && !j) buildIndex(!e.shiftKey); }}>
            <i class=${'dot ' + (indexed ? 'ok' : 'idle')}></i>
            <b>${indexed ? PDC.t('gui.indexed', null, 'indexed') : PDC.t('gui.no_index', null, 'no index')}</b>
            ${indexed ? html`<span class="muted small-text">${PDC.fmtInt(s.index_files)} ${PDC.t('gui.files_unit', null, 'files')} \u00B7 ${PDC.fmtInt(s.index_chunks)} ${PDC.t('gui.units', null, 'units')}</span>` : null}
            <i class="reidx" aria-hidden="true">\u21BB</i>
          </button>
          ${(s.cache_ttl && s.cache_ttl.state && s.cache_ttl.state !== 'local') ? html`
            <span class="chip" id="costTtlChip" title=${'hosted prompt-cache TTL and live session spend'
              + (s.subagent_cost_usd ? ' (subagents $' + Number(s.subagent_cost_usd).toFixed(4) + ')' : '')}>
              <b>${'\u23F1 ' + s.cache_ttl.state
                + (s.cache_ttl.remaining_s > 0 ? ' ' + Math.round(s.cache_ttl.remaining_s) + 's' : '')
                + ' \u00B7 $' + Number(s.session_cost_usd || 0).toFixed(4)}</b>
            </span>` : null}
          ${(!teleVisible && s.usage && s.usage.calls) ? html`
            <span class="chip" id="usageChip" title=${'model usage this session (' + Math.round(s.usage.seconds) + 's)'}>
              <b>${s.usage.calls + ' ' + PDC.t('gui.calls', null, 'calls') + ' \u00B7 ' + PDC.fmtTokens(s.usage.tokens_in) + ' in / ' + PDC.fmtTokens(s.usage.tokens_out) + ' out'
                + (s.usage.cache_hit ? ' \u00B7 cache ' + Math.round(s.usage.cache_hit * 100) + '%' : '')
                + (s.usage.cost ? ' \u00B7 $' + Number(s.usage.cost).toFixed(4) : '')}</b>
            </span>` : null}
          <span class=${'phase ' + phase} id="phaseChip"
                title=${PDC.t('gui.engine_phase', null, 'engine phase')}>${phaseName}</span>
        </div>
      </div>
    </header>`;
}

function placeDropdown(wrap, menu) {
  const btn = wrap ? (wrap.querySelector('.menubtn') || wrap.querySelector('button') || wrap) : null;
  if (!btn || !menu) return;
  const r = btn.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const pad = 8, gap = 4;
  const mw = menu.offsetWidth || 230;
  // Horizontal: right-align to the trigger, clamped inside the viewport.
  let left = r.right - mw;
  left = Math.max(pad, Math.min(left, vw - mw - pad));
  menu.style.left = Math.round(left) + 'px';
  menu.style.right = 'auto';
  menu.style.bottom = 'auto';
  // Vertical: open downward, clamped by `max-height: calc(100vh - --menu-top - 12px)`.
  const top = r.bottom + gap;
  menu.style.top = Math.round(top) + 'px';
  menu.style.setProperty('--menu-top', Math.round(top) + 'px');
}

function Menu(props) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);
  const dropRef = useRef(null);
  useEffect(() => {
    if (!open) return;
    const closeOn = (e) => { if (wrapRef.current && !wrapRef.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false); };
    const t = setTimeout(() => document.addEventListener('mousedown', closeOn), 0);
    document.addEventListener('keydown', onKey);
    return () => { clearTimeout(t); document.removeEventListener('mousedown', closeOn); document.removeEventListener('keydown', onKey); };
  }, [open]);
  useEffect(() => {
    if (open) placeDropdown(wrapRef.current, dropRef.current);
  }, [open, props.children]);
  return html`
    <span class="menuwrap" ref=${wrapRef}>
      <span class="menubtn" onClick=${() => setOpen(!open)}>${props.button}</span>
      ${open ? html`<div class="dropdown" role="menu" ref=${dropRef} onClick=${() => setOpen(false)}>${props.children}</div>` : null}
    </span>`;
}
function MenuItem(props) {
  return html`<button class="menuitem" disabled=${!!props.disabled} title=${props.title || ''}
                       onClick=${() => { if (!props.disabled) props.action(); }}>${props.label}</button>`;
}

// ---------------------------------------------------------------- how tab ----
function PathBadges(props) {
  const parts = String(props.text || '').split(/\s*→\s*/);
  return html`<span class="how-path">${parts.map((p, i) =>
    html`<span key=${i} class="how-step">${p}</span>`)}</span>`;
}

function CopyBlock(props) {
  return html`<div class=${'how-cmd' + (props.lang ? ' ' + props.lang : '')}>
    <pre><code>${props.text}</code></pre>
    <button class="ghost small" title="copy to the clipboard"
            onClick=${() => copyText(props.text)}>Copy</button>
  </div>`;
}

function HowFlags(props) {
  const flags = props.flags || [];
  const common = props.common || [];
  if (!flags.length && !common.length) return null;
  return html`<details class="how-flags">
    <summary>Flags (${flags.length}${common.length ? ' + ' + common.length + ' common' : ''})</summary>
    <ul>
      ${flags.map((f, i) => html`<li key=${'f' + i}><code>${f.flag}</code>: ${f.help}</li>`)}
      ${common.length ? html`<li class="muted"><b>Common project flags</b></li>` : null}
      ${common.map((f, i) => html`<li key=${'c' + i}><code>${f.flag}</code>: ${f.help}</li>`)}
    </ul>
  </details>`;
}

function HowAnswer(props) {
  const r = props.r || {};
  const M = r.matches || {};
  const gui = M.gui || [], cli = M.cli || [], settings = M.settings || [];
  return html`<div class="how-answer">
    <div class="how-meta">
      <span class=${'tag ' + (r.used_model ? 'act' : '')}>${r.used_model ? 'model synthesis' : 'deterministic reference'}</span>
      ${r.model_error ? html`<span class="muted small-text">model skipped: ${r.model_error}</span>` : null}
    </div>
    ${r.used_model && r.answer ? html`<div class="how-model md">${md(r.answer)}</div>` : null}
    ${gui.length ? html`<section class="how-sec">
      <h4>In the GUI</h4>
      ${gui.map((item, i) => html`<div key=${'g' + i} class="how-card">
        <div class="how-card-title">${item.title}</div>
        <div class="how-desc">${item.summary}</div>
        ${(item.steps || []).map((s, n) => html`<div key=${n} class="how-step-row">
          <${PathBadges} text=${s} /></div>`)}
      </div>`)}
    </section>` : null}
    ${cli.length ? html`<section class="how-sec">
      <h4>In the Terminal (CLI)</h4>
      ${cli.map((item, i) => html`<div key=${'c' + i} class="how-card">
        <div class="how-card-title"><code>pedacito ${item.name}</code></div>
        <div class="how-desc">${item.summary}</div>
        <div class="muted small-text"><code>${item.usage}</code></div>
        ${(item.examples || []).map((ex, n) => html`<${CopyBlock} key=${n} text=${ex} lang="sh" />`)}
        <${HowFlags} flags=${item.flags} common=${item.common ? (r.common_flags || []) : []} />
      </div>`)}
    </section>` : null}
    ${settings.length ? html`<section class="how-sec">
      <h4>Relevant Settings (<code>config.toml</code>)</h4>
      ${settings.map((item, i) => html`<div key=${'s' + i} class="how-card">
        <div class="how-card-title"><code>${item.key}</code>
          <span class="tag">${item.default_text}</span></div>
        <div class="how-desc">${item.help}</div>
        <div class="how-step-row"><${PathBadges} text=${item.gui} /></div>
        <div class="row how-actions">
          <button class="small" onClick=${() => openSetting(item.key)}>Open in Settings</button>
          ${item.profile_gui ? html`<span class="muted small-text">${item.profile_gui}</span>` : null}
        </div>
        <${CopyBlock} text=${item.toml} lang="toml" />
      </div>`)}
    </section>` : null}
    ${!gui.length && !cli.length && !settings.length ? html`
      <div class="tip">No reference item matched that question. Try one of the
      topic chips above, or ask about a command, a GUI panel, or a setting
      name.</div>` : null}
  </div>`;
}

function HowPane() {
  const hw = S.how;
  return html`<div id="howPane">
    <div class="how-hero">
      <div class="how-lede">Ask how to do anything in the CLI, where a feature
        lives in the GUI, or what a setting does. This drawer never touches your
        coding thread, and the reference answer works without a model.</div>
      <div class="how-chips">
        ${HOW_TOPICS.map((t, i) => html`<button key=${i} class="how-chip"
          onClick=${() => askHow(t[1])}>${t[0]}</button>`)}
      </div>
      <label class="chk how-model"><input type="checkbox" checked=${hw.useModel}
        onchange=${(e) => { S.how.useModel = e.target.checked; emit(); }} />
        Use model synthesis when a model server is reachable (falls back to the
        built-in reference automatically)</label>
    </div>
    ${hw.query ? html`<div class="how-question"><span class="tag">question</span>
      <b>${hw.query}</b></div>` : null}
    ${hw.loading ? html`<div class="tip">Searching the CLI, GUI navigation and
      settings reference…</div>` : null}
    ${hw.error ? html`<div class="note-box err">${hw.error}</div>` : null}
    ${hw.answer && !hw.loading ? html`<${HowAnswer} r=${hw.answer} />` : null}
  </div>`;
}

// The ? Help drawer: an ephemeral side panel above the composer. Esc closes
// it and focus returns to the ? Help button. It owns its own question input,
// so the composer draft is never read or written here.
function HelpDrawer() {
  const inRef = useRef(null);
  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape' && !e.defaultPrevented) { e.preventDefault(); helpClose(); }
    };
    document.addEventListener('keydown', onKey);
    if (inRef.current) inRef.current.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      const active = document.activeElement;
      if (!active || active === document.body || (active.closest && active.closest('#helpDrawer'))) {
        const btn = $('helpBtn');
        if (btn) btn.focus();
      }
    };
  }, []);
  const label = PDC.t('gui.help.close', null, 'Close help (Esc)');
  return html`<section id="helpDrawer" class="help-drawer" role="dialog" aria-modal="false"
      aria-labelledby="helpTitle">
    <div class="help-head">
      <b id="helpTitle">? ${PDC.t('gui.help.title', null, 'Help')}</b>
      <span class="muted small-text grow">${PDC.t('gui.help.subtitle', null, 'Answers stay out of this chat thread.')}</span>
      <button class="ghost small" onClick=${clearHow}>${PDC.t('gui.clear', null, 'Clear')}</button>
      <button class="small" title=${label} aria-label=${label} onClick=${helpClose}>\u00d7</button>
    </div>
    <div class="help-ask">
      <input ref=${inRef} id="helpInput" type="text" spellcheck="false" autocomplete="off"
             aria-label=${PDC.t('gui.help.input_label', null, 'Ask about pedacito')}
             placeholder=${PDC.t('gui.help.placeholder', null, 'e.g. how do I disable thinking?')}
             defaultValue=${S.how.draft || ''}
             oninput=${(e) => { S.how.draft = e.target.value; }}
             onkeydown=${(e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); askHow(S.how.draft); } }} />
      <button class="small primary" onClick=${() => askHow(S.how.draft)}>${PDC.t('gui.help.ask', null, 'Ask')}</button>
    </div>
    <div class="help-body"><${HowPane} /></div>
  </section>`;
}

// ------------------------------------------------------------------- chat ----


// ---- Prompt/Spec Architect ----
// One click turns the composer brief into a sectioned spec (objective, files,
// interface contracts, requirements, edge cases, verification). The original
// text is kept in S.ui.previousPrompt so the step can be undone, and repeated
// refines keep the FIRST original -- undo always returns the untouched brief.

// --------------------------------------------------------------- composer ----
// ✨ Creative / UI-polish mode: forces the warm designer persona for the next
// run. Off is not "cold" -- creative_auto still detects design tasks on its own.

// ---- @file / @symbol autocomplete -------------------------------------------
// The menu is deliberately tiny: the server already fuzzy-matches the warm
// index, so each keystroke is one GET and no model work. Boundary matching
// keeps an email (`user@example.com`) from opening it.

// `@session:<id>` picks offer a closed session's distilled summary. chat.js owns
// the menu and asks /api/context/suggest; this wraps that one request so a
// `session:` or `ses` query also lists recent sessions. A pick inserts
// `@session:<id>`, which select.py resolves to the bounded summary block.
const SESSION_PICK_TTL_MS = 15000;
let sessionPickCache = { at: 0, root: '', rows: [] };

function sessionPickItems(query) {
  const want = String(query || '').trim().toLowerCase();
  const root = String((S.status && S.status.root) || '');
  const fresh = Date.now() - sessionPickCache.at < SESSION_PICK_TTL_MS
    && sessionPickCache.root === root;
  const load = fresh ? Promise.resolve(sessionPickCache.rows)
    : PDC.api('/api/sessions').then((j) => {
      const rows = ((j && j.sessions) || []).filter((s) => !s.archived).map((s) => ({
        kind: 'session',
        label: s.title || s.session_id,
        insert: '@session:' + s.session_id,
        detail: (s.mode || 'chat') + ' \u00B7 ' + s.session_id,
      }));
      sessionPickCache = { at: Date.now(), root: root, rows: rows };
      return rows;
    }, () => []);
  return load.then((rows) => rows.filter((x) => (
    String(x.label) + ' ' + String(x.detail)).toLowerCase().indexOf(want) >= 0).slice(0, 8));
}

const ctxSuggestApi = PDC.api;
PDC.api = (path, body, method) => {
  const m = /^\/api\/context\/suggest\?q=([^&]*)$/.exec(String(path || ''));
  if (!m || body !== undefined || method) return ctxSuggestApi(path, body, method);
  let q = '';
  try { q = decodeURIComponent(m[1]); } catch (e) { return ctxSuggestApi(path, body, method); }
  const lower = q.toLowerCase();
  if (lower.indexOf('session:') === 0) {
    return sessionPickItems(q.slice('session:'.length)).then((items) => (
      { ok: true, query: q, items: items, suggestions: items }));
  }
  if (lower.indexOf('ses') === 0) {
    return Promise.all([ctxSuggestApi(path, body, method), sessionPickItems(q)])
      .then(([j, picks]) => {
        const files = (j && (j.items || j.suggestions)) || [];
        const items = picks.concat(files).slice(0, 20);
        return Object.assign({}, j, { items: items, suggestions: items });
      });
  }
  return ctxSuggestApi(path, body, method);
};

// ---- persistent project rules (.pedacito/rules.md) --------------------------


// ---------------------------------------------------------------- diff pane --


// ------------------------------------------------- right pane: ACTIVITY & PLAN -
// The right column is one ACTIVITY & PLAN panel: this pane carries the Engine
// V2 telemetry (`status.engine` -- live phase, counters, the requirement
// ledger, recent gather/microloop actions) and the Plan checklist pane sits
// right below it. Without engine data the classic activity-steps feed renders
// exactly as before, so Auto-mode checklists and transcripts are unchanged.


// Live tool-call cards for an interleaved run: one compact collapsible card
// per tool call (paired with its result by id), plus edit, gate-error and
// finish cards. <details> keeps them collapsed by default; the CSS uses the
// same theme variables as the rest of the Activity pane.


// ------------------------------------------------------- workspace pane ----
// The bottom-right panel: Files / Backups / Logs, plus a 🌐 Preview tab that
// appears whenever the project has HTML pages (live, read-only iframe fed by
// /preview/). The #term element and the preview iframe stay mounted in every
// tab so the live Term buffer never resets and the page keeps its state.
const WS_TABS = [['files', 'Files'], ['backups', 'Backups'], ['logs', 'Logs']];

function WorkspacePane() {
  const s = S.status, j = s.job;
  const termRef = useRef(null);
  useEffect(() => {
    if (termRef.current && !term) {
      term = new Term(termRef.current);
      if (pendingTermText !== null) {
        term.reset(pendingTermText);
        pendingTermText = null;
      }
      if (termBuf) { term.write(termBuf); termBuf = ''; }
    }
  }, []);
  const tabs = [['files', PDC.t('gui.panel.files', null, 'Files')], ['runner', '\u25B6 ' + PDC.t('gui.run', null, 'Run')]]
    .concat(S.ws.pages.length ? [['preview', '\uD83C\uDF10 ' + PDC.t('gui.panel.preview', null, 'Preview')]] : [])
    .concat([['prompt', '\uD83E\uDDEA ' + PDC.t('gui.panel.prompt', null, 'Prompt')],
             ['trace', '\u2315 ' + PDC.t('gui.panel.trace', null, 'Trace')],
             ['backups', PDC.t('gui.panel.backups', null, 'Backups')],
             ['logs', PDC.t('gui.panel.logs', null, 'Logs')]]);
  let tab = S.ws.tab;
  if (tab === 'preview' && !S.ws.pages.length) tab = 'runner';  // saved tab, no pages
  const idxSet = S.ws.indexedSet || new Set();
  const flt = S.ws.filter.trim().toLowerCase();
  const all = S.ws.files || [];
  const shown = (flt ? all.filter((f) => f.toLowerCase().indexOf(flt) >= 0) : all).slice(0, 600);
  const fileRow = (f) => {
    const i = f.lastIndexOf('/');
    const base = i < 0 ? f : f.slice(i + 1);
    const dir = i < 0 ? '' : f.slice(0, i);
    return html`
      <div key=${f} class="wsrow" title=${f}>
        <button class="ws-open" title="preview"
                onClick=${() => previewFile(f)}>
          <span class="ws-base">${base}</span>${dir ? html`<span class="ws-dir">${dir}/</span>` : null}
        </button>
        ${idxSet.has(f) ? html`<span class="tag idx" title="in the index">indexed</span>` : null}
        <span class="grow"></span>
        <button class="ws-at" title="insert @${f} into the chat input"
                onClick=${() => insertRef(f)}>@</button>
      </div>`;
  };
  const snap = S.ws.backups[0] || (s.snapshots || [])[0] || null;
  const snapName = snap ? (snap.name || snap) : '';
  return html`
    <section class=${'panel' + (S.ui.wsCollapsed ? ' collapsed' : '')} id="wsPanel">
      <div class="panel-head">
        <div id="wsTabs" role="tablist">
          ${tabs.map(([k, lbl]) => html`
            <button key=${k} role="tab" aria-selected=${tab === k ? 'true' : 'false'}
                    class=${tab === k ? 'on' : ''}
                    onClick=${() => setWsTab(k)}>${lbl}</button>`)}
        </div>
        <span class="muted small-text grow ws-sub">
          ${tab === 'files' ? (!S.statusLoaded ? PDC.t('gui.opening_workspace', null, 'Opening workspace\u2026')
            : !s.root ? 'no project open'
            : S.ws.loading ? PDC.t('gui.indexing_files', { n: PDC.fmtInt(all.length) }, 'indexing {n} files\u2026')
            : PDC.fmtInt(S.ws.indexed.length) + ' of ' + PDC.fmtInt(all.length) + ' files indexed')
          : tab === 'backups' ? 'undo a Task/Edit or Auto write'
          : tab === 'runner' ? 'preview + one-click commands'
          : tab === 'prompt' ? PDC.t('gui.prompt.subtitle', null, 'read-only \\u00b7 hashes and counts, no prompt text')
          : tab === 'trace' ? PDC.t('gui.trace.subtitle', null, 'live \u00b7 spans, timings, prompts, KV cache')
          : tab === 'preview' ? 'read-only \\u00B7 reloads when a run finishes'
          : 'live output'}
        </span>
        ${tab === 'logs' ? html`
          <label class="chk"><input type="checkbox" checked=${S.ui.termFollow}
                 onchange=${(e) => { S.ui.termFollow = e.target.checked; if (term) { term.follow = e.target.checked; if (e.target.checked) term.schedule(); } }} />follow</label>
          <button class="ghost small" onClick=${() => clearTerm()}>Clear</button>` : null}
        <button class="ghost small" title="collapse / expand"
                onClick=${() => { S.ui.wsCollapsed = !S.ui.wsCollapsed; emit(); }}>${S.ui.wsCollapsed ? '\u25B2' : '\u25BC'}</button>
      </div>
      <div class="ws-body" id="wsFiles" hidden=${tab !== 'files'}>
        <div class="ws-tools">
          <input type="text" class="grow" placeholder="filter files\u2026"
                 spellcheck="false" value=${S.ws.filter}
                 oninput=${(e) => { S.ws.filter = e.target.value; emit(); }} />
          <button class="small" disabled=${S.ws.loading || !s.root} title="rescan the project folder"
                  onClick=${() => loadFiles(true)}>\u27F3</button>
        </div>
        ${!S.statusLoaded ? html`<div class="tip">${PDC.t('gui.opening_workspace', null, 'Opening workspace\u2026')}</div>`
        : !s.root ? html`<div class="tip">Open a project to browse its files.</div>`
        : S.ws.loading && !all.length ? html`<div class="tip">Scanning the workspace\u2026</div>`
        : !shown.length ? html`<div class="tip">${all.length ? 'No file matches the filter.' : 'No files found.'}</div>`
        : html`<div class="ws-list">${shown.map(fileRow)}</div>`}
        <div class="muted small-text ws-foot" hidden=${!all.length}>
          ${'Showing ' + PDC.fmtInt(shown.length) + ' of ' + PDC.fmtInt(all.length) + ' files'
            + (S.ws.truncated ? ' \u00B7 scan capped at ' + PDC.fmtInt(all.length) : '')}
        </div>
      </div>
      <div class="ws-body" id="wsPreview" hidden=${tab !== 'preview'}>
        <div class="ws-tools">
          <select class="grow" title="page to preview" value=${S.ws.page}
                  onchange=${(e) => setPreviewPage(e.target.value)}>
            ${S.ws.pages.map((p) => html`<option key=${p} value=${p}>${p}</option>`)}
          </select>
          <button class="small" title="reload the page"
                  onClick=${() => loadPreview(true)}>\u27F3 Refresh</button>
          <button class="small" title="open this page in a new browser tab"
                  onClick=${openPreviewTab}>\u2197 New tab</button>
        </div>
        ${S.ws.page
          ? html`<iframe id="live-preview-frame" sandbox="allow-scripts"
                         title=${'Live preview of ' + S.ws.page}
                         src=${previewSrc(S.ws.page, S.ws.previewRev)}></iframe>`
          : html`<div class="tip">No HTML pages in this project yet \u2014 create one and it shows up here.</div>`}
      </div>
      <div class="ws-body" id="wsRunner" hidden=${tab !== 'runner'}>
        ${!s.root ? html`<div class="tip">Open a project to preview and run it.</div>`
        : (() => {
          const t = S.ws.targets || { web: [], commands: [] };
          const web = t.web || [];
          const cmds = t.commands || [];
          const out = S.ws.runOut;
          return html`
            <div class="runner-preview">
              <div class="ws-tools">
                <select class="grow" title="static page to preview" value=${S.ws.runPage}
                        disabled=${!web.length}
                        onchange=${(e) => setRunPage(e.target.value)}>
                  ${web.length ? web.map((p) => html`<option key=${p.path} value=${p.path}>${p.path}</option>`)
                    : html`<option value="">no HTML entrypoint</option>`}
                </select>
                <button class="small" disabled=${!S.ws.runPage}
                        title="reload the live preview" onClick=${reloadRunnerPreview}>\u27F3 Reload Preview</button>
                <button class="small" disabled=${!S.ws.runPage}
                        title="open this page in a browser tab" onClick=${openRunnerPreview}>\u2197 New tab</button>
              </div>
              ${S.ws.runPage
                ? html`<iframe class="runner-frame" sandbox="allow-scripts"
                               title=${'Live app preview of ' + S.ws.runPage}
                               src=${runnerSrc(S.ws.runPage, S.ws.runRev)}></iframe>`
                : html`<div class="tip">No <code>index.html</code>, <code>public/index.html</code> or <code>dist/index.html</code> yet \u2014 create one and it appears here live.</div>`}
            </div>
            <div class="runner-cmd">
              <select title="detected runnable target" value=${S.ws.runCmd}
                      onchange=${(e) => { S.ws.runCmd = e.target.value; emit(); }}>
                ${cmds.length ? cmds.map((c) => html`<option key=${c.id} value=${c.id}>${c.label}</option>`)
                  : html`<option value="">no entrypoint detected</option>`}
              </select>
              <input type="text" class="grow" spellcheck="false" value=${S.ws.runCustom}
                     placeholder="or type a command (argv, no shell)"
                     oninput=${(e) => { S.ws.runCustom = e.target.value; }} />
              <button class="small primary" disabled=${S.ws.runRunning}
                      onClick=${runProjectCommand}>${S.ws.runRunning ? 'Running\u2026' : '\u25B6 Run'}</button>
            </div>
            ${out ? html`
              <div class=${'runner-out' + (out.ok ? '' : ' failed')}>
                <div class="runner-out-head">
                  <b class=${out.ok ? 'ok' : 'bad'}>${out.ok ? 'OK' : 'FAILED'} \u00B7 exit ${out.exit_code}</b>
                  <span class="muted small-text ellip">${out.command} \u00B7 ${PDC.fmtInt(out.duration_ms)} ms</span>
                  <span class="grow"></span>
                  ${!out.ok ? html`<button class="small danger" title="put the command, exit code and traceback into the Task composer"
                        onClick=${fixRunnerCrash}>\u2691 Fix This Crash</button>` : null}
                </div>
                ${out.stdout ? html`<pre class="runner-pre">${out.stdout}</pre>` : null}
                ${out.stderr ? html`<pre class="runner-pre err">${out.stderr}</pre>` : null}
                ${out.traceback_summary && String(out.stderr || '').indexOf(out.traceback_summary) < 0
                  ? html`<pre class="runner-pre err">${out.traceback_summary}</pre>` : null}
              </div>` : null}
          `;
        })()}
      </div>
      <div class="ws-body" id="wsTrace" hidden=${tab !== 'trace'}>
        ${tab === 'trace' ? html`<${TraceTab} />` : null}
      </div>
      <div class="ws-body" id="wsPrompt" hidden=${tab !== 'prompt'}>
        <div class="ws-tools">
          <select class="grow" title="report run" value=${S.prompt.runId}
                  onchange=${(e) => { S.prompt.runId = e.target.value; loadPromptReport(true); }}>
            <option value="">${PDC.t('gui.prompt.latest', null, 'latest report')}</option>
            ${S.prompt.reports.map((id) => html`<option key=${id} value=${id}>${id}</option>`)}
          </select>
          <select title="compare with" value=${S.prompt.compare}
                  onchange=${(e) => { S.prompt.compare = e.target.value; loadPromptReport(true); }}>
            <option value="">${PDC.t('gui.prompt.no_compare', null, 'no comparison')}</option>
            ${S.prompt.reports.filter((id) => id !== (S.prompt.report && S.prompt.report.run_id))
              .map((id) => html`<option key=${id} value=${id}>${id}</option>`)}
          </select>
          <button class="small" disabled=${S.prompt.loading}
                  onClick=${() => loadPromptReport(true)}>\u27F3 ${PDC.t('gui.prompt.refresh', null, 'Refresh')}</button>
        </div>
        ${!s.root ? html`<div class="tip">${PDC.t('gui.prompt.no_project', null, 'Open a project to inspect its prompt reports.')}</div>`
        : S.prompt.loading && !S.prompt.report ? html`<div class="tip">${PDC.t('gui.prompt.loading', null, 'Loading the prompt report\u2026')}</div>`
        : !S.prompt.report ? html`<div class="tip">${S.prompt.error || PDC.t('gui.prompt.empty', null, 'No prompt report yet \u2014 run a Task or Auto job; the report stores hashes and counts only.')}</div>`
        : (() => {
            const r = S.prompt.report;
            const sections = r.sections || [];
            const total = sections.reduce((n, x) => n + (x.token_count || 0), 0);
            const diff = S.prompt.diff;
            return html`
              <div class="prompt-summary">
                <span class="prompt-model">${r.model || '-'}</span>
                <span class="muted small-text">${r.run_id}</span>
                <span class="grow"></span>
                <span class="muted small-text">${PDC.t('gui.prompt.prefix', { count: r.prefix_message_count }, 'prefix ' + r.prefix_message_count + ' msg')} \u00B7 #${String(r.prefix_hash || '').slice(0, 12)}</span>
                <span class="prompt-total">${PDC.fmtInt(total)} ${PDC.t('gui.prompt.tokens', null, 'tokens')}</span>
              </div>
              <div class="prompt-actions">
                <span class="muted small-text">${(r.schema_actions || []).length + ' ' + PDC.t('gui.prompt.schema', null, 'actions') + ' \u00B7 ' + ((r.pruned && Object.keys(r.pruned).length) || 0) + ' ' + PDC.t('gui.prompt.pruned', null, 'pruned')}</span>
              </div>
              <div class="prompt-list">
                <div class="prompt-head">
                  <span>#</span><span>${PDC.t('gui.prompt.section', null, 'section')}</span><span>${PDC.t('gui.prompt.tokens', null, 'tokens')}</span><span>${PDC.t('gui.prompt.method', null, 'method')}</span><span>${PDC.t('gui.prompt.disposition', null, 'state')}</span><span>hash</span>
                </div>
                ${sections.map((x) => html`
                  <div key=${x.name} class="prompt-row" title=${x.reason || ''}>
                    <span class="prompt-ord">${x.ordinal}</span>
                    <span class="prompt-name">${x.name}${x.reason ? html`<span class="prompt-reason">${x.reason}</span>` : null}</span>
                    <span class="prompt-num">${x.token_count == null ? '-' : PDC.fmtInt(x.token_count)}</span>
                    <span class="prompt-method">${x.count_method}</span>
                    <span class=${'prompt-disp ' + (x.disposition || '')}>${x.disposition}</span>
                    <span class="prompt-hash mono">${'#' + String(x.content_hash || '').slice(0, 10)}</span>
                  </div>`)}
              </div>
              ${r.pruned && Object.keys(r.pruned).length ? html`
                <div class="prompt-pruned">
                  <b>${PDC.t('gui.prompt.pruned', null, 'pruned / dropped')}</b>
                  ${Object.keys(r.pruned).map((k) => html`<div key=${k} class="prompt-pruned-row"><code>${k}</code><span>${r.pruned[k]}</span></div>`)}
                </div>` : null}
              ${diff ? html`
                <div class="prompt-diff">
                  <b>${PDC.t('gui.prompt.compare', null, 'Compared with') + ' ' + diff.compare_run_id}</b>
                  <span class="muted small-text">${(diff.sections.added || []).length + ' ' + PDC.t('gui.prompt.added', null, 'added') + ' \u00B7 ' + (diff.sections.removed || []).length + ' ' + PDC.t('gui.prompt.removed', null, 'removed') + ' \u00B7 ' + (diff.sections.changed || []).length + ' ' + PDC.t('gui.prompt.changed', null, 'changed') + ' \u00B7 ' + (diff.totals.delta >= 0 ? '+' : '') + diff.totals.delta + ' ' + PDC.t('gui.prompt.tokens', null, 'tokens')}</span>
                  ${(diff.sections.changed || []).slice(0, 40).map((c) => html`
                    <div key=${c.name} class="prompt-pruned-row"><code>${c.name}</code><span>${c.fields.join(', ')} \u00B7 ${c.before.token_count} \u2192 ${c.after.token_count}</span></div>`)}
                </div>` : null}
            `;
          })()}
      </div>
      <div class="ws-body" id="wsBackups" hidden=${tab !== 'backups'}>
        <div class="ws-tools">
          <button class="small danger" disabled=${!!j || !snapName}
                  title=${snapName ? 'restore ' + snapName : 'no snapshot yet'}
                  onClick=${() => restoreBackup(snapName)}>\u21BA Restore last backup</button>
          <button class="small" onClick=${() => loadBackups(true)} title="relist snapshots">\u27F3</button>
          <span class="muted small-text grow">${'backups taken before writes (' + PDC.fmtInt(S.ws.backups.length) + ')'}</span>
        </div>
        ${!S.ws.backups.length ? html`<div class="tip">No snapshots yet \u2014 direct writes and reviewed accepts back up the originals first.</div>`
        : html`<div class="ws-list">${S.ws.backups.map((b, i) => html`
          <div key=${b.name} class="wsrow" title=${b.name}>
            <span class="ws-base mono">${b.name}</span>
            ${i === 0 ? html`<span class="tag idx" title="newest snapshot">newest</span>` : null}
            <span class="muted small-text">${PDC.fmtInt(b.files)} file(s) \u00B7 ${fmtTime(b.time)}</span>
            <span class="grow"></span>
            <button class="small" disabled=${!!j} title="copy this snapshot back over the working tree"
                    onClick=${() => restoreBackup(b.name)}>Restore</button>
          </div>`)}</div>`}
      </div>
      <div class="ws-body" id="wsLogs" hidden=${tab !== 'logs'}>
        <div id="term" ref=${termRef}
             onwheel=${() => { const el = termRef.current;
               if (term && term.follow && el && el.scrollTop + el.clientHeight < el.scrollHeight - 40) {
                 term.follow = false; S.ui.termFollow = false; emit(); } }}></div>
      </div>
    </section>`;
}

// --------------------------------------------------------------------- app ---
function diffMode() {
  if (!S.review) return 'none';
  return S.ui.diffOpen ? 'expanded' : 'collapsed';
}

// ---- Non-blocking Security Notice banner -----------------------------------
// Shown above the workspace whenever /api/state reports unacknowledged
// secrets or unignored sensitive files. It never blocks the composer: every
// action is an explicit HTTP call, and Dismiss hides it for this page session.
function SecurityBanner() {
  const sec = S.status.security || {};
  const findings = sec.findings || [];
  const files = sec.unignored_sensitive_files || [];
  if ((!findings.length && !files.length) || S.ui.securityDismissed) return null;
  const ack = (fingerprint) => {
    PDC.api('/api/security/ack', { fingerprints: [fingerprint] })
      .then(refreshState, () => PDC.toast('Could not acknowledge that finding.', true));
  };
  const ackAll = () => {
    PDC.api('/api/security/ack', { all: true })
      .then(refreshState, () => PDC.toast('Could not acknowledge findings.', true));
  };
  const gitignore = () => {
    PDC.api('/api/security/gitignore', {})
      .then((j) => { PDC.toast('Added ' + ((j.added || []).join(', ') || '.env') + ' to .gitignore.'); refreshState(); },
        () => PDC.toast('Could not update .gitignore.', true));
  };
  return html`
    <div id="securityNotice" role="status" aria-live="polite">
      <div class="security-head">
        <span>\u26A0 ${PDC.t('gui.security.title', null, 'Security Notice')}</span>
        <span class="grow">${PDC.t('gui.security.desc', null, 'Potential credentials are present in this workspace. Nothing was sent or changed without your choice.')}</span>
        <button class="ghost small" title=${PDC.t('gui.security.dismiss_title', null, 'dismiss this notice for now')}
                onClick=${() => { S.ui.securityDismissed = true; emit(); }}>${PDC.t('gui.dismiss', null, 'Dismiss')}</button>
      </div>
      ${findings.length ? html`
        <ul class="security-list">
          ${findings.map((f) => html`
            <li key=${f.fingerprint} class="security-row">
              <code>${f.file}:${f.line}</code>
              <span class="mask">[${f.kind}] ${f.masked_preview}</span>
              <button class="small" title=${PDC.t('gui.security.ack_title', null, 'ignore this exact key from now on')}
                      onClick=${() => ack(f.fingerprint)}>${PDC.t('gui.security.ack', null, 'Acknowledge (Ignore)')}</button>
            </li>`)}
        </ul>
        ${findings.length > 1 ? html`
          <div class="security-actions">
            <button class="small" onClick=${ackAll}>${PDC.t('gui.security.ack_all', { count: findings.length }, 'Acknowledge all (' + findings.length + ')')}</button>
          </div>` : null}` : null}
      ${files.length ? html`
        <ul class="security-list">
          ${files.map((f) => html`
            <li key=${'file:' + f.file} class="security-row">
              <code>${f.file}</code>
              <span class="mask">${f.kind === 'unignored_env' ? PDC.t('gui.security.unignored_env', null, 'environment secrets file is not ignored by .gitignore') : PDC.t('gui.security.unignored_cred', null, 'credential file is not ignored by .gitignore')}</span>
            </li>`)}
        </ul>` : null}
      ${(sec.unignored_env || []).length ? html`
        <div class="security-actions">
          <button class="small primary" onClick=${gitignore}>${PDC.t('gui.security.add_gitignore', null, 'Add .env to .gitignore')}</button>
        </div>` : null}
    </div>`;
}

// ---- Non-blocking Update notice (pedacito.update) ---------------------------
// A slim, dismissible banner when the startup check found a newer release on
// PyPI. Update streams the detected upgrade command into a small output
// drawer; exit 0 offers Restart, a failure (or an editable install) shows the
// output plus the manual command. In-flow like SecurityBanner: it pushes the
// workspace down, never covers a control, and never opens a modal.
function UpdateBanner() {
  const info = S.status.update;
  const run = S.status.update_run || {};
  const manual = S.ui.updateManual || '';
  const dismissed = S.ui.updateDismissed;
  const showBanner = !!(info && info.update_available
    && (!dismissed || isNewerVersion(info.latest, dismissed)));
  const showRun = !S.ui.updateRunHidden
    && !!(run.running || run.ok === true || run.ok === false || manual);
  if (!showBanner && !showRun) return null;
  const startUpgrade = () => {
    S.ui.updateManual = '';
    S.ui.updateRunHidden = false;
    PDC.api('/api/update/run', {}).then((j) => {
      if (j.ok) { S.ui.updateDrawerOpen = true; refreshState(); }
      else {
        // Editable install or opt-out: no command to run, show instructions.
        S.ui.updateManual = j.detail || 'Upgrade unavailable.';
        S.ui.updateDrawerOpen = true; emit();
      }
    }, () => PDC.toast('Could not start the upgrade.', true));
  };
  const restart = () => {
    PDC.api('/api/update/restart', {}).then((j) => {
      if (!j.ok) PDC.toast(j.detail || 'Could not restart.', true);
    });
  };
  const stopUpgrade = () => {
    PDC.api('/api/update/cancel', {}).then((j) => {
      if (!j.ok) PDC.toast(j.detail || 'Could not stop the upgrade.', true);
      refreshState();
    }, () => PDC.toast('Could not stop the upgrade.', true));
  };
  const runLabel = run.running ? PDC.t('gui.update.upgrading', null, 'Upgrading\u2026')
    : run.ok === true ? PDC.t('gui.update.finished', null, 'Upgrade finished')
    : run.ok === false ? PDC.t('gui.update.failed', null, 'Upgrade failed') : PDC.t('gui.update.upgrade', null, 'Upgrade');
  const runNote = run.running ? (run.command || []).join(' ')
    : run.ok === true ? PDC.t('gui.update.restart_note', null, 'Restart Pedacito to run the new version.')
    : run.ok === false ? (run.detail || PDC.t('gui.update.see_output', null, 'See the output below.'))
    : manual;
  return html`
    <div id="updateNotice" role="status" aria-live="polite">
      ${showBanner ? html`
        <div class="update-head">
          <span>\u2B06 ${PDC.t('gui.update.available', { version: info.latest }, 'Pedacito v' + info.latest + ' is available')}</span>
          <span class="grow">${PDC.t('gui.update.current', { version: info.current }, '(you have ' + info.current + ')')}</span>
          <button class="small primary" disabled=${!!run.running}
                  title=${PDC.t('gui.update.run_title', null, 'run the detected upgrade command')}
                  onClick=${startUpgrade}>${PDC.t('gui.update.btn', null, 'Update')}</button>
          <button class="ghost small" title=${PDC.t('gui.update.dismiss_title', null, 'hide this notice until a newer release')}
                  onClick=${() => { S.ui.updateDismissed = info.latest; writeUpdateDismissed(info.latest); emit(); }}>${PDC.t('gui.dismiss', null, 'Dismiss')}</button>
        </div>` : null}
      ${showRun ? html`
        <div class="update-run">
          <div class="update-head">
            <span>${runLabel}</span>
            <span class="grow">${runNote}</span>
            ${run.ok === true && !run.running ? html`
              <button class="small primary" onClick=${restart}>${PDC.t('gui.update.restart', null, 'Restart Pedacito')}</button>` : null}
            ${run.running ? html`
              <button class="small danger" disabled=${!!run.cancelling}
                      title=${PDC.t('gui.update.stop_title', null, 'stop the upgrade process and its children')}
                      onClick=${stopUpgrade}>${run.cancelling ? PDC.t('gui.stopping', null, 'Stopping\u2026') : PDC.t('gui.stop', null, 'Stop')}</button>` : null}
            <button class="ghost small"
                    onClick=${() => { S.ui.updateDrawerOpen = !S.ui.updateDrawerOpen; emit(); }}>
              ${S.ui.updateDrawerOpen ? PDC.t('gui.update.hide_output', null, 'Hide output') : PDC.t('gui.update.show_output', null, 'Show output')}</button>
            ${!run.running ? html`
              <button class="ghost small" title=${PDC.t('gui.update.close_title', null, 'hide this upgrade panel')}
                      onClick=${() => { S.ui.updateRunHidden = true; S.ui.updateManual = ''; emit(); }}>${PDC.t('common.close', null, 'Close')}</button>` : null}
          </div>
          ${run.ok === false && info && info.instructions ? html`
            <p class="update-manual">${info.instructions}</p>` : null}
          ${S.ui.updateDrawerOpen ? html`
            <pre class="update-out">${run.output || manual || PDC.t('gui.update.no_output', null, '(no output yet)')}</pre>` : null}
        </div>` : null}
    </div>`;
}

function PopoutAgents() {
  useEffect(() => {
    let alive = true;
    const poll = () => {
      PDC.api('/api/agents').then((j) => {
        if (!alive || !j || !j.ok) return;
        S.ui.popoutAgents = j.agents || [];
        emit();
      }, () => {});
    };
    poll();
    const t = setInterval(poll, 3000);
    return () => { alive = false; clearInterval(t); };
  }, []);
  const rows = S.ui.popoutAgents || [];
  const enc = (sid) => encodeURIComponent(sid);
  const act = (sid, verb, payload, okText) => PDC.api('/api/agents/' + enc(sid) + '/' + verb, payload)
    .then((j) => { if (j && j.ok) PDC.toast(okText); else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true); },
      () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true));
  const showDiff = (a) => PDC.api('/api/agents/' + enc(a.session_id) + '/diff').then((j) => {
    if (!j || !j.ok) { PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true); return; }
    const files = j.changed_files || [];
    const parts = [
      files.length ? h('ul', { class: 'agent-files' }, files.map((f) => h('li', { text: f }))) : null,
      j.truncated ? h('div', { class: 'muted small-text', text: PDC.t('gui.agents.truncated', null, 'Diff shortened to the first 200 KB.') }) : null,
      h('pre', { class: 'diffwrap mono', style: 'max-height:60vh;overflow:auto;white-space:pre;margin:0',
        text: j.diff || PDC.t('gui.agents.no_diff', null, 'No changes against HEAD.') }),
    ];
    PDC.modal(PDC.t('gui.agents.diff_modal', { id: a.session_id }, 'Diff of ' + a.session_id),
      h('div', {}, parts), [{ label: 'Close' }], { wide: true });
  }, () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true));
  return html`
    <div class="popout-head">
      <h2>${PDC.t('gui.agents.title', null, 'Agents')}</h2>
      <span class="muted small-text">${rows.length ? rows.length + ' session(s)' : ''}</span>
    </div>
    <div class="popout-body">
      ${!rows.length ? html`<div class="tip">${PDC.t('gui.agents.empty', null, 'No live sessions. Background runs appear here while they run; start one with --background.')}</div>` : rows.map((a) => {
        const st = a.state || 'idle';
        const active = AGENT_ACTIVE.indexOf(st) >= 0;
        const prog = a.progress || {};
        const progText = prog.max_steps ? (prog.step || 0) + ' / ' + prog.max_steps : (prog.phase || '');
        const tokens = (a.tokens && a.tokens.total) || 0;
        const cost = Number(a.cost_usd || 0);
        const files = a.changed_files || [];
        const tagClass = 'tag agent-' + st + (st === 'running' ? ' act' : st === 'waiting_permission' ? ' warn' : '');
        return html`
          <div key=${a.session_id} class="note-box agent-card">
            <div class="row">
              <b class="ellip">${a.task || PDC.t('gui.agents.no_task', null, '(no task yet)')}</b>
              <span class=${tagClass}>${PDC.t('gui.agents.status.' + st, null, st)}</span>
              ${a.background ? html`<span class="tag">${PDC.t('gui.agents.background', null, 'background')}</span>` : null}
              <span class="grow"></span>
            </div>
            <div class="muted small-text">
              <span class="mono">${a.session_id || ''}</span>${progText ? ' \u00b7 ' + progText : ''}
              ${' \u00b7 ' + PDC.t('gui.agents.tokens', { count: PDC.fmtInt(tokens) }, PDC.fmtInt(tokens) + ' tokens')}
              ${' \u00b7 $' + cost.toFixed(4)}
            </div>
            ${a.error ? html`<div class="note-box err">${a.error}</div>` : null}
            ${files.length ? html`<ul class="agent-files">${files.slice(0, 20).map((f) => html`<li key=${f}>${f}</li>`)}</ul>` : null}
            <div class="agent-actions">
              <button class="small" onClick=${() => act(a.session_id, 'attach', {}, PDC.t('gui.agents.attach_ok', { id: a.session_id }, 'Attached to ' + a.session_id + '.'))}>${PDC.t('gui.agents.attach', null, 'Attach')}</button>
              <button class="small" disabled=${!active} onClick=${() => PDC.prompt(PDC.t('gui.agents.steer_prompt', null, 'Steer this session'), '', PDC.t('gui.agents.steer_ok', null, 'Send'), PDC.t('gui.agents.steer_ph', null, 'e.g. skip the migration and focus on tests')).then((text) => { if (text) act(a.session_id, 'steer', { message: text }, PDC.t('gui.agents.steer_sent', null, 'Note queued for the session.')); })}>${PDC.t('gui.agents.steer', null, 'Steer')}</button>
              <button class="small danger" disabled=${!active} onClick=${() => PDC.confirm(PDC.t('gui.agents.cancel_confirm', null, "Cancel this session's run? Anything it already wrote stays on disk."), PDC.t('gui.agents.cancel', null, 'Cancel'), true).then((ok) => { if (ok) act(a.session_id, 'cancel', {}, PDC.t('gui.agents.cancelled', null, 'Cancel requested.')); })}>${PDC.t('gui.agents.cancel', null, 'Cancel')}</button>
              <button class="small" onClick=${() => showDiff(a)}>${PDC.t('gui.agents.diff', null, 'Diff')}</button>
            </div>
          </div>`;
      })}
    </div>`;
}

// Execution Trace Inspector (views/trace.js): fetched on first open only, so
// the boot bundle and the /api/state poll never pay for it.
let traceViewLoad = null;
function loadTraceView() {
  if (!traceViewLoad) {
    traceViewLoad = import('./views/trace.js').then(() => emit(), () => {
      traceViewLoad = null;
      PDC.toast(PDC.t('gui.trace.load_failed', null, 'Could not load the Trace inspector.'), true);
    });
  }
  return traceViewLoad;
}
function TraceTab() {
  useEffect(() => { loadTraceView(); }, []);
  const View = PDC.TraceView;
  return View ? html`<${View} />`
    : html`<div class="tip">${PDC.t('gui.trace.loading_view', null, 'Loading the Trace inspector\u2026')}</div>`;
}
function TracePopout() {
  return html`
    <div class="popout-head">
      <h2>${PDC.t('gui.trace.title', null, 'Execution Trace')}</h2>
    </div>
    <div class="popout-body"><${TraceTab} /></div>`;
}

function App() {
  const [, force] = useState(0);
  const appRef = useRef(null);
  const rightRef = useRef(null);
  useEffect(() => {
    const fn = () => force((x) => x + 1);
    subs.add(fn);
    return () => { subs.delete(fn); };
  }, []);
  const s = S.status;
  const dm = diffMode();
  const popout = S.ui.popout;
  return html`
    <div id="shell">
      ${popout ? html`<div id="popout" data-popout=${popout}>${popout === 'diff' ? html`<${ReviewPane} />`
        : popout === 'trace' ? html`<${TracePopout} />` : html`<${PopoutAgents} />`}</div>` : null}
      <${TopBar} />
      <${SessionTabBar} />
      <${SecurityBanner} />
      <${UpdateBanner} />
      <main id="app" ref=${appRef} data-diff=${dm}>
        <section class="panel" id="chatPanel">
          <div class="panel-head">
            <h2>${PDC.t('gui.panel.chat', null, 'Chat')}</h2>
            <span class="muted small-text grow" id="busyLbl">
              ${s.job ? (s.job.cancelled ? PDC.t('gui.stopping', null, 'Stopping\u2026') : s.job.title + '\u2026') : ''}</span>
            <${LlmHeartbeat} />
            ${dm === 'collapsed' ? html`
              <button class="small primary" id="diffPill" title=${PDC.t('gui.diff.pill_title', null, 'show the staged diff beside the chat')}
                      onClick=${() => { S.ui.diffOpen = true; emit(); }}>
                \u29C6 ${s.review.pending ? PDC.t('gui.diff.review_staged', null, 'Review staged') : PDC.t('gui.diff.review', null, 'Review')}
                ${(s.review.files || []).length ? ' \u00B7 ' + s.review.files.filter((f) => !f.source).length + ' ' + PDC.t('gui.files_unit', null, 'file(s)') : ''} \u2014 ${PDC.t('gui.expand', null, 'expand')}</button>` : null}
            <select id="threadSel" title=${PDC.t('gui.thread.select_title', null, "this project's saved conversations")}
                    value=${s.active_thread_id || ''} disabled=${!!s.job}
                    onchange=${(e) => selectThread(e.target.value)}>
              ${(s.threads || []).map((t) => html`
                <option key=${t.id} value=${t.id}>${t.title_custom ? '\u270E ' : ''}${t.title} \u00b7 ${t.message_count} msg${t.message_count === 1 ? '' : 's'}</option>`)}
            </select>
            <button class="ghost small" id="newThread" title=${PDC.t('gui.thread.new_title', null, 'start a new conversation (this one stays saved in the project)')}
                    disabled=${!!s.job} onClick=${newThread}>+ ${PDC.t('gui.new', null, 'New')}</button>
            <button class="ghost small" id="renameThreadBtn" title=${PDC.t('gui.thread.rename_title', { title: s.thread_title || 'this conversation' }, 'rename \u201c' + (s.thread_title || 'this conversation') + '\u201d')}
                    disabled=${!!s.job || !s.active_thread_id} onClick=${renameThread}>${PDC.t('gui.rename', null, 'Rename')}</button>
            <button class="ghost small danger" id="delThread" title=${PDC.t('gui.thread.delete_title', null, 'delete this conversation and its saved thread')}
                    disabled=${!!s.job} onClick=${deleteCurrentThread}>${PDC.t('gui.delete', null, 'Delete')}</button>
            <button class="ghost small" id="clearChat" title=${S.mode === 'how' ? PDC.t('gui.how.clear_title', null, 'Clear the How / Help answer') : PDC.t('gui.thread.clear_title', null, 'clear the conversation')}
                    onClick=${() => (S.mode === 'how' ? clearHow() : PDC.api('/api/clear', {}))}>${PDC.t('gui.clear', null, 'Clear')}</button>
          </div>
          <${MessageList} />
          ${S.howDrawer.open ? html`<${HelpDrawer} />` : null}
          <${Composer} />
        </section>
        <div class="splitter" title="drag to resize" onMousedown=${dragChat(appRef)}></div>
        <section class="panel" id="diffPanel">
          <${ReviewPane} />
        </section>
        <div class="splitter" title="drag to resize" onMousedown=${dragRight(appRef)}></div>
        <aside class="panelcol" id="rightPane" ref=${rightRef}>
          <${ActivityPane} />
          <${PlanPane} />
          <div class="splitter h" id="split2" title="drag to resize" onMousedown=${dragTerm(rightRef)}></div>
          <${WorkspacePane} />
        </aside>
      </main>
      <${TelemetryBar} />
      <nav id="mobileTabs" role="tablist">
        <button role="tab" aria-selected=${S.ui.view === 'chat' ? 'true' : 'false'}
                data-view="chat" class=${S.ui.view === 'chat' ? 'on' : ''} onClick=${() => setView('chat')}>${PDC.t('gui.panel.chat', null, 'Chat')}</button>
        <button role="tab" aria-selected=${S.ui.view === 'diff' ? 'true' : 'false'}
                data-view="diff" class=${S.ui.view === 'diff' ? 'on' : ''}
                disabled=${dm === 'none'} onClick=${() => { S.ui.diffOpen = true; setView('diff'); }}>${PDC.t('gui.panel.changes', null, 'Changes')}</button>
        <button role="tab" aria-selected=${S.ui.view === 'right' ? 'true' : 'false'}
                data-view="right" class=${S.ui.view === 'right' ? 'on' : ''} onClick=${() => setView('right')}>${PDC.t('gui.panel.activity', null, 'Activity')}</button>
      </nav>
    </div>`;
}

// --------------------------------------------------------------- settings ----
// settings.js is the legacy (non-module-style) editor UI; load it once, after
// PDC exists, so its Settings dialog stays available without a rewrite.
let settingsReady = false;
const settingsPromise = import('./settings.js').then(() => { settingsReady = true; }, () => {});
function callSettings(opts) {
  if (settingsReady) { if (PDC.openSettings) PDC.openSettings(opts); }
  else settingsPromise.then(() => { if (PDC.openSettings) PDC.openSettings(opts); });
}

// ------------------------------------------------------------------- boot ----
function initViewState() {
  if (S.ui.view) document.body.dataset.view = S.ui.view;
}

// Native pop-out routes (`?view=agent|diff|trace&popout=1`): parsed before first
// paint so the shell renders a full-viewport pop-out instead of the workspace.
(function initPopout() {
  try {
    const params = new URLSearchParams(location.search);
    if (params.get('popout') !== '1') return;
    const view = params.get('view') || '';
    if (view !== 'agent' && view !== 'diff' && view !== 'trace') return;
    S.ui.popout = view;
    S.ui.view = view;
    document.body.dataset.popout = '1';
    document.body.dataset.view = view;
  } catch (e) {}
})();

render(html`<${App}/>`, $('root'));
initViewState();
loadI18n();
loadActiveTheme();
loadSnapshot();
setInterval(() => { if (!document.hidden) refreshState(); }, 2500);
// pywebview (debug=False) disables the native reload shortcuts: F5 and
// Ctrl/Cmd+R reload the UI in place; the desktop window and running jobs stay.
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey
      && (e.key === 'p' || e.key === 'P' || e.key === 'l' || e.key === 'L')) {
    if (job()) {
      e.preventDefault();
      PDC.toast('Cannot switch model mid-run; wait for turn to finish.', true);
      return;
    }
    const select = $('profile');
    if (select && !select.disabled) {
      const options = Array.from(select.options).filter((o) => !o.disabled);
      const current = options.findIndex((o) => o.value === select.value);
      const delta = (e.key === 'p' || e.key === 'P') ? 1 : -1;
      const next = options[(Math.max(0, current) + delta + options.length) % options.length];
      if (next && next.value !== select.value) {
        e.preventDefault();
        select.value = next.value;
        switchProfile(next.value);
      }
    }
    return;
  }
  const reloadKey = e.key === 'F5'
    || ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && (e.key === 'r' || e.key === 'R'));
  if (!reloadKey) return;
  e.preventDefault();
  window.location.reload();
});

// --------------------------------------------------- remote workspace / PWA ---
// Register the offline-shell service worker (static assets only; the worker
// itself never caches API responses or tokens). Then, when the page was opened
// from a pairing URI (`?pair=CODE`), exchange the one-time code for a bearer
// token + CSRF value and keep them in memory for the session.
(function initRemote() {
  if ('serviceWorker' in navigator &&
      (location.protocol === 'https:' ||
       ['localhost', '127.0.0.1', '::1'].includes(location.hostname))) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  const params = new URLSearchParams(location.search);
  const code = params.get('pair');
  if (code) {
    history.replaceState(null, '', location.pathname + location.hash);
    PDC.api('/api/remote/pair', { code: code }).then((j) => {
      if (j.ok && j.token) {
        PDC.remote = { token: j.token, csrf: j.csrf || '' };
        PDC.toast(PDC.t('gui.remote.paired', null, 'Paired with the remote workspace.'));
        refreshState();
      } else {
        PDC.toast(j.detail || 'Pairing failed', true);
      }
    });
  }
})();


export { $, HowPane, LiveStreamDrawer, MODES, MODE_ORDER, OPTS, PDC, PLAN_HINT, S, add, btwClose, btwToggle, buildIndex, callSettings, clear, composerHeightNow, consolidateSession, diffMode, dismissUpdateReminder, dragComposer, emit, h, helpToggle, imageGenDialog, isNewerVersion, isReminderDismissed, job, jobActive, loadFiles, loadRunnerTargets, md, opt, refreshState, runAsTaskFromConfirm, runAutoAnyway, saveOpts, scheduleModeCheck, send, setAutoRoute, setComposerH, setPostEditVerify, setPromptDraft, setReasoningEffort, setView, stop, switchToTaskMode, toggleComposer, writeDraft };
