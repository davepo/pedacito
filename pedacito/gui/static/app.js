// pedacito gui -- the Preact + HTM workspace.
//
// vendor.js is the vendored `htm/preact/standalone` bundle (no CDN, no npm at
// run time). Everything renders declaratively from one store: Server-Sent
// Events mutate the store, `emit()` schedules a re-render, and Preact's keyed
// diff updates text nodes in place -- so input focus, scroll positions and
// open dropdowns survive live updates. Model-written text always becomes
// vnodes / text, never innerHTML.
import { html, render, useState, useEffect, useRef, useMemo, useCallback } from './vendor.js';

import { ALLOWED_IMAGE_MIMES, AssistantMsg, Composer, FoldMsg, Hello, MAX_COMPOSE_TEXT_CHARS, MAX_GUI_BODY_BYTES, MAX_IMAGE_ATTACHMENTS, MAX_IMAGE_ATTACH_BYTES, MessageList, MessageView, OptField, QuestionCard, ReviewCard, SystemMsg, UserMsg, askScratchpadProjectChoice, askTruncatedInputDecision, attachFiles, clearContextSuggest, composeTextPreview, confirmAiSummaries, contextMention, ctxSuggestTimer, estimateJsonBytes, handlePromptPaste, hasRedactedPlaceholder, inputEl, insertPinned, looksLikeScratchpadEdit, makeImageThumb, openRulesDialog, profileSupportsVision, refinePrompt, removePinned, requestContextSuggest, restoreRedactedQueueText, stick, toggleCreative, undoRefine, wireAttachmentItem } from './views/chat.js';
import { ActivityPane, CalibrationBadge, InterleavedFeed, LlmHeartbeat, PlanPane, TelemetryBar, actParts, applyPlanPayload, calChoicesTip, ilvBrief, loadPlan, loadPromptReport, planEdit, savePlan, tuneTip } from './views/plan.js';
import { ReviewPane, branchFromCheckpoint, codeLine, cpTime, decide, editBox, fetchCheckpoints, fileHunks, hselOf, loadCheckpoints, loadDiffFile, loadReview, markedCells, openArena, openCheckpointsDialog, openGitDialog, reloadReview, restoreCheckpoint, setDiffMode, toggleEdit, toggleFileSel, toggleHunk, uniLine } from './views/review.js';
import { AGENT_ACTIVE, HardwareBadge, PopoutAgents, _gb, _gbShort, _memCompact, _memText, agentsDialog, procsDialog, serversDialog } from './views/agents.js';
import { HelpDrawer, HowPane } from './views/help.js';
import { openBenchmarks } from './views/benchmarks.js';
import { SecurityBanner } from './views/security.js';
import { decidePermission, syncPermissionModal } from './views/permission.js';
import { SearchMessageList, SessionTabItem, SessionsSidebar, clearScopedDraft, closeGuiSession, loadRecentSessions, persistSessionDrafts, pruneScopedMap, readScopedDraft, readSessionDrafts, safeJsonMap, scopeKey, threadScopeKey, toggleSessionsSidebar, writeScopedDraft } from './views/sessions.js';
import { openIndexScopeModal } from './views/index_scope.js';
import { md } from './views/markdown.js';
import { CommandPalette, closePalette, openPalette } from './views/palette.js';
import { WorkspaceFilesView, openFileViewer } from './views/file_viewer.js';
import { RunnerTabView, loadRunnerTargets, openRunnerDrawer, runnerSrc } from './views/runner_drawer.js';
import { applyThemeTokens, buildThemeManagerUI, clearThemeTokens, openThemeManagerModal } from './views/themes.js';
import { askBtw, browseDialog, btwClear, btwClose, btwToggle, checksDialog, consolidateSession, deleteCurrentThread, openMemoryDialog, openPruneDialog, openRenameSymbolDialog, openResetDialog, renameThread, restoreDialog, securityPreflight } from './views/dialogs.js';
import { LiveStreamDrawer, Menu, MenuItem, WorkspaceBackupsTab, WorkspacePreviewTab, WorkspacePromptTab, askHow, buildIndex, collapseDone, composerHeightNow, connect, dragChat, dragComposer, dragRight, dragTerm, helpClose, helpOpen, helpToggle, isForceStopReady, jobActive, loadBackups, loadFiles, loadPreview, loadSnapshot, newThread, openProject, peek, reconcileMessages, runAsTaskFromConfirm, runAutoAnyway, scheduleModeCheck, selectThread, sessionPickItems, setAllowSubagents, setAutoRoute, setComposerH, setPostEditVerify, setPromptDraft, setReasoningEffort, setView, setWsTab, startNewProject, startRun, stop, stopButtonLabel, stopButtonTitle, switchSessionProfile, switchToTaskMode, toggleComposer, useForceStopReady } from './views/workspace.js';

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
  const m = String(method || (body === undefined ? 'GET' : 'POST')).toUpperCase();
  const hasBody = body !== undefined && m !== 'GET' && m !== 'HEAD';
  const headers = {};
  if (hasBody || method) headers['Content-Type'] = 'application/json';
  if (S.activeSessionId && S.activeSessionId !== GUI_DEFAULT_SESSION) {
    headers['X-Pedacito-Session'] = S.activeSessionId;
  }
  if (PDC.remote && PDC.remote.token) {
    headers['Authorization'] = 'Bearer ' + PDC.remote.token;
    if (PDC.remote.csrf) headers['X-Pedacito-CSRF'] = PDC.remote.csrf;
  }
  const opts = hasBody
    ? { method: m, headers, body: JSON.stringify(body || {}) }
    : { method: m, headers };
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

// Stylistic Persona Pack labels
PDC.personaLabel = (slot, fallback) => {
  const labels = (S && S.status && S.status.persona_labels) || null;
  if (labels && typeof labels[slot] === 'string' && labels[slot]) return labels[slot];
  return fallback !== undefined ? fallback : '';
};
PDC.isPicardMode = () => !!(S && S.status && (S.status.picard_mode || (S.status.persona_pack && S.status.persona_pack !== 'default')));
PDC.picardText = (normalText) => {
  const lbl = PDC.personaLabel('action', '');
  if (lbl) return lbl;
  return (S && S.status && S.status.picard_mode) ? PDC.t('picard.action', null, 'Make It So') : normalText;
};
PDC.picardTitle = (normalText, baseTitle) => {
  if (!PDC.isPicardMode() && !PDC.personaLabel('action', '') && !PDC.personaLabel('cancel', '') && !PDC.personaLabel('confirm', '') && !PDC.personaLabel('approve_plan', '')) return baseTitle || '';
  const sem = String(normalText || '').trim();
  const base = String(baseTitle || '').trim();
  if (!sem) return base;
  if (!base) return sem;
  return base.toLowerCase().indexOf(sem.toLowerCase()) >= 0 ? base : (sem + ' \u2014 ' + base);
};

// ------------------------------------------------------------------- i18n ----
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
  lsSet('pedacito_lang', code);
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
      else lsSet('pedacito_settings_sync', String(Date.now()));
    }, () => {});
  }
};
function loadI18n() {
  return PDC.api('/api/i18n').then((j) => {
    if (!j || !j.ok) return;
    if (j.catalogs) PDC.i18n = j.catalogs;
    if (Array.isArray(j.supported) && j.supported.length) PDC.supportedLangs = j.supported;
    const saved = lsGet('pedacito_lang', '') || '';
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

// Built-in hosted-provider catalog.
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

// ----------------------------------------------------- modal stack manager ---
const GENERIC_PERSONA_LABELS = new Set(['ok', 'submit', 'confirm']);
let modalSeq = 0;
const modalStack = [];
const MODAL_FOCUSABLE = 'button:not(:disabled),[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex]:not([tabindex="-1"])';

function _modalFocusables(box) {
  if (!box) return [];
  return Array.from(box.querySelectorAll(MODAL_FOCUSABLE)).filter((el) => {
    if (el.hidden || el.closest('[hidden]')) return false;
    const cs = typeof getComputedStyle === 'function' ? getComputedStyle(el) : null;
    return !cs || (cs.display !== 'none' && cs.visibility !== 'hidden');
  });
}

function _syncModalChrome() {
  const hasModal = modalStack.length > 0;
  const top = hasModal ? modalStack[modalStack.length - 1] : null;
  const shell = $('shell');
  if (shell) {
    shell.inert = hasModal;
    if (hasModal) shell.setAttribute('aria-hidden', 'true');
    else shell.removeAttribute('aria-hidden');
  }
  if (document.body) document.body.classList.toggle('modal-open', hasModal);
  modalStack.forEach((entry, idx) => {
    const isTop = entry === top;
    entry.overlay.inert = !isTop;
    if (isTop) entry.overlay.removeAttribute('aria-hidden');
    else entry.overlay.setAttribute('aria-hidden', 'true');
    entry.overlay.style.zIndex = String(100 + idx * 10);
  });
}

function _onModalKeyDown(e) {
  if (!modalStack.length) return;
  const top = modalStack[modalStack.length - 1];
  if (e.key === 'Escape' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    if (top && !top.opts.locked) {
      e.preventDefault();
      e.stopPropagation();
      top.close();
    }
    return;
  }
  if (e.key === 'Tab' && top && top.box) {
    const focusables = _modalFocusables(top.box);
    if (!focusables.length) {
      e.preventDefault();
      top.box.focus({ preventScroll: true });
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === first || active === top.box || !top.box.contains(active)) {
        e.preventDefault();
        last.focus({ preventScroll: true });
      }
    } else if (active === last || !top.box.contains(active)) {
      e.preventDefault();
      first.focus({ preventScroll: true });
    }
  }
}

PDC.modalStack = modalStack;
PDC.topModal = () => (modalStack.length ? modalStack[modalStack.length - 1] : null);

PDC.modal = (title, body, buttons, opts) => {
  opts = opts || {};
  const id = ++modalSeq;
  const prevFocus = document.activeElement;
  const overlay = h('div', { class: 'overlay', 'data-modal-id': String(id) });
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    const idx = modalStack.findIndex((m) => m.id === id);
    if (idx >= 0) modalStack.splice(idx, 1);
    overlay.remove();
    if (!modalStack.length) document.removeEventListener('keydown', _onModalKeyDown, true);
    _syncModalChrome();
    const nextTop = modalStack.length ? modalStack[modalStack.length - 1] : null;
    if (nextTop && nextTop.box && nextTop.box.isConnected) {
      const f = _modalFocusables(nextTop.box)[0] || nextTop.box;
      try { f.focus({ preventScroll: true }); } catch (e) {}
    } else if (prevFocus && prevFocus.isConnected && typeof prevFocus.focus === 'function') {
      try { prevFocus.focus({ preventScroll: true }); } catch (e) {}
    }
    if (opts.onClose) opts.onClose();
  };
  const foot = h('div', { class: 'modal-foot' });
  (buttons || []).forEach((b) => {
    const rawLabel = String(b.label || '').trim().toLowerCase();
    const isGeneric = GENERIC_PERSONA_LABELS.has(rawLabel);
    const usePersona = !!(b.primary && !b.danger && !b.noPicard && !b.noPersona && (b.personaSlot || isGeneric));
    const shownLabel = usePersona ? (b.personaSlot ? (PDC.personaLabel(b.personaSlot, '') || PDC.picardText(b.label)) : PDC.picardText(b.label)) : b.label;
    const shownTitle = usePersona ? PDC.picardTitle(b.label, b.title) : (b.title || '');
    foot.appendChild(h('button', {
      class: b.primary ? 'primary' : (b.danger ? 'danger' : ''), text: shownLabel,
      title: shownTitle || null,
      disabled: !!b.disabled,
      onclick: () => { if (b.disabled) return; const keep = b.onclick && b.onclick(close); if (keep !== false && !b.stay) close(); }
    }));
  });
  const titleId = 'modalTitle-' + id;
  const box = h('div', {
    class: 'modal' + (opts.narrow ? ' narrow' : '') + (opts.wide ? ' wide' : ''),
    role: 'dialog',
    'aria-modal': 'true',
    'aria-labelledby': titleId,
    tabIndex: -1,
  },
    h('div', { class: 'modal-head' }, h('h3', { id: titleId, text: title }),
      opts.locked ? null : h('button', { class: 'ghost', text: '\u2715', 'aria-label': PDC.t('common.close', null, 'Close'), onclick: close })),
    h('div', { class: 'modal-body' }, body),
    (buttons && buttons.length) ? foot : null);
  overlay.appendChild(box);
  overlay.addEventListener('mousedown', (e) => {
    if (e.target !== overlay) return;
    e.preventDefault();
    e.stopPropagation();
    const top = modalStack[modalStack.length - 1];
    if (!opts.locked && top && top.id === id) close();
  });
  if (!modalStack.length) document.addEventListener('keydown', _onModalKeyDown, true);
  const entry = { id, overlay, box, opts, close, prevFocus };
  modalStack.push(entry);
  document.body.appendChild(overlay);
  _syncModalChrome();
  const initialFocus = _modalFocusables(box).find((el) => !el.classList.contains('ghost')) || _modalFocusables(box)[0] || box;
  try { initialFocus.focus({ preventScroll: true }); } catch (e) {}
  return { close: close, box: box, body: box.querySelector('.modal-body') };
};

PDC.confirm = (text, okLabel, danger) => new Promise((resolve) => {
  let done = false;
  let opts = {};
  if (danger && typeof danger === 'object') {
    opts = danger;
    danger = !!opts.danger;
  } else if (okLabel && typeof okLabel === 'object') {
    opts = okLabel;
    okLabel = opts.okLabel;
    danger = opts.danger;
  }
  const isDanger = danger === true;
  const noPersona = !!opts.noPersona;
  const semLabel = okLabel || 'OK';
  const useConfirmPersona = !isDanger || GENERIC_PERSONA_LABELS.has(String(semLabel).trim().toLowerCase());
  const okText = noPersona ? semLabel : (useConfirmPersona ? (PDC.personaLabel('confirm', '') || PDC.picardText(semLabel)) : semLabel);
  const cancelLabel = PDC.t('common.cancel', null, 'Cancel');
  const cancelText = (isDanger || noPersona) ? cancelLabel : PDC.personaLabel('cancel', cancelLabel);
  PDC.modal(PDC.t('gui.confirm_title', null, 'Please confirm'), h('p', { text: text, style: 'white-space:pre-wrap;margin:0' }), [
    { label: cancelText, title: PDC.picardTitle(cancelLabel) || null, noPersona: true, onclick: () => { done = true; resolve(false); } },
    { label: okText, title: PDC.picardTitle(semLabel) || null, primary: !isDanger, danger: !!isDanger, noPersona: true, onclick: () => { done = true; resolve(true); } }
  ], { narrow: true, onClose: () => { if (!done) resolve(false); } });
});

function showExitError(detail) {
  const body = h('div', {},
    h('div', {
      id: 'exitError', class: 'note-box err', role: 'alert',
      text: PDC.t('gui.exit_failed', { detail: detail }, 'Could not stop the GUI server: ' + detail),
    }),
    h('p', {
      class: 'muted small-text', style: 'margin:8px 0 0',
      text: PDC.t('gui.exit_failed_hint', null,
        'Try again. If it still fails, close the terminal window running pedacito gui.'),
    }));
  PDC.modal(PDC.t('gui.exit_failed_title', null, 'Could not stop the server'), body, [
    { label: PDC.t('common.close', null, 'Close'), noPersona: true },
    { label: PDC.t('common.retry', null, 'Retry'), primary: true, noPersona: true,
      onclick: () => { stopGuiServer(); } },
  ], { narrow: true });
}

function stopGuiServer() {
  return PDC.api('/api/shutdown', {}).then((j) => {
    const statusOk = !j || j._status === undefined || (j._status >= 200 && j._status < 300);
    if (!j || j.ok === false || !statusOk) {
      const detail = (j && (j.detail || j.error)) || PDC.t('errors.unknown', null, 'Something went wrong.');
      const err = new Error(detail);
      err.detail = detail;
      throw err;
    }
    document.body.innerHTML = '<div style="padding:80px 20px;text-align:center;font:16px sans-serif;color:#8b91a0">'
      + PDC.t('gui.exit_stopped', null, 'pedacito gui has stopped. You can close this tab.') + '</div>';
  }).catch((err) => {
    const detail = (err && err.detail)
      ? err.detail
      : PDC.t('errors.connection_failed', null, 'Could not reach the server.');
    showExitError(detail);
  });
}

PDC.prompt = (title, initial, okLabel, placeholder, opts) => new Promise((resolve) => {
  if (typeof okLabel === 'object' && okLabel !== null) {
    opts = okLabel; okLabel = opts.okLabel; placeholder = opts.placeholder;
  } else if (typeof placeholder === 'object' && placeholder !== null) {
    opts = placeholder; placeholder = opts.placeholder;
  }
  opts = opts || {};
  let done = false;
  const semLabel = okLabel || 'OK';
  const isMulti = !!opts.multiline;
  const preserveWs = !!(opts.preserveWhitespace || isMulti);
  const valOf = () => (preserveWs ? inp.value : inp.value.trim());
  const inp = isMulti
    ? h('textarea', {
        value: initial || '',
        rows: String(opts.rows || 8),
        spellcheck: false,
        class: 'grow mono queue-edit-ta',
        style: 'width:100%;min-height:140px;white-space:pre;overflow:auto;',
        placeholder: placeholder || '',
      })
    : h('input', {
        type: opts.password ? 'password' : 'text',
        value: initial || '',
        autocomplete: opts.password ? 'off' : null,
        class: 'grow',
        placeholder: placeholder || '',
      });
  const body = isMulti
    ? h('div', {},
        opts.note ? h('p', { class: 'muted small-text', style: 'margin:0 0 8px', text: opts.note }) : null,
        inp)
    : h('div', { class: 'row' }, inp);
  const submit = (closeFn) => {
    const out = valOf();
    if (opts.validate) {
      const err = opts.validate(out);
      if (err) { PDC.toast(err, true); return false; }
    }
    done = true;
    if (closeFn) closeFn();
    resolve(out);
    return true;
  };
  const m = PDC.modal(title || 'Prompt', body, [
    { label: PDC.personaLabel('cancel', 'Cancel'), title: PDC.picardTitle('Cancel') || null, onclick: () => { done = true; resolve(null); } },
    { label: PDC.picardText(semLabel), title: PDC.picardTitle(semLabel), primary: true, stay: true, onclick: (close) => submit(close) }
  ], { narrow: !isMulti, wide: isMulti, onClose: () => { if (!done) resolve(null); } });
  inp.addEventListener('keydown', (e) => {
    if (isMulti) {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(m.close); }
      return;
    }
    if (e.key === 'Enter') { e.preventDefault(); submit(m.close); }
  });
  setTimeout(() => { inp.focus(); }, 30);
});

PDC.browse = browseDialog;

// ------------------------------------------------ live permission broker ---
PDC.decidePermission = decidePermission;

// ------------------------------------------------------- markdown to vnodes ---
PDC.md = md;

// ------------------------------------------------- guarded storage & scope ----
const MEM_LOCAL = Object.create(null);
const MEM_SESSION = Object.create(null);
let storageDenied = false;

function markStorageDenied() {
  if (!storageDenied) {
    storageDenied = true;
    if (typeof S !== 'undefined' && S && S.ui) {
      S.ui.storageDenied = true;
      emit();
    }
  }
}

function lsGet(key, fallback) {
  try {
    const v = localStorage.getItem(key);
    return v !== null ? v : (Object.prototype.hasOwnProperty.call(MEM_LOCAL, key) ? MEM_LOCAL[key] : (fallback !== undefined ? fallback : null));
  } catch (e) {
    markStorageDenied();
    return Object.prototype.hasOwnProperty.call(MEM_LOCAL, key) ? MEM_LOCAL[key] : (fallback !== undefined ? fallback : null);
  }
}
function lsSet(key, val) {
  const s = String(val);
  MEM_LOCAL[key] = s;
  try { localStorage.setItem(key, s); return true; }
  catch (e) { markStorageDenied(); return false; }
}
function lsRemove(key) {
  delete MEM_LOCAL[key];
  try { localStorage.removeItem(key); return true; }
  catch (e) { markStorageDenied(); return false; }
}
function ssGet(key, fallback) {
  try {
    const v = sessionStorage.getItem(key);
    return v !== null ? v : (Object.prototype.hasOwnProperty.call(MEM_SESSION, key) ? MEM_SESSION[key] : (fallback !== undefined ? fallback : null));
  } catch (e) {
    markStorageDenied();
    return Object.prototype.hasOwnProperty.call(MEM_SESSION, key) ? MEM_SESSION[key] : (fallback !== undefined ? fallback : null);
  }
}
function ssSet(key, val) {
  const s = String(val);
  MEM_SESSION[key] = s;
  try { sessionStorage.setItem(key, s); return true; }
  catch (e) { markStorageDenied(); return false; }
}
function ssRemove(key) {
  delete MEM_SESSION[key];
  try { sessionStorage.removeItem(key); return true; }
  catch (e) { markStorageDenied(); return false; }
}

(function probeStorage() {
  const k = '__pdc_storage_probe__';
  try {
    localStorage.setItem(k, '1');
    localStorage.removeItem(k);
    sessionStorage.setItem(k, '1');
    sessionStorage.removeItem(k);
  } catch (e) {
    storageDenied = true;
  }
})();

const GUI_DEFAULT_SESSION = 'gui-default';
const DRAFT_KEY = 'pedacito_draft_prompt';
const SCOPED_OPTS_KEY = 'pdc_scoped_opts_v1';

function scopeIdentityOf(s, sid) {
  s = s || S.status || {};
  return {
    workspace: String(s.root || '__scratchpad__'),
    session: String(sid || s.session_id || S.activeSessionId || GUI_DEFAULT_SESSION),
    thread: String(s.active_thread_id || '__default__'),
  };
}
function currentScope(modeOverride) {
  const id = (RT && RT.resolvedIdentity) ? RT.resolvedIdentity : scopeIdentityOf(S.status, S.activeSessionId);
  return {
    workspace: id.workspace,
    session: id.session,
    thread: id.thread,
    mode: String(modeOverride || (typeof S !== 'undefined' ? S.mode : 'auto-route') || 'auto-route'),
  };
}

function readDraft() {
  if (typeof RT === 'undefined' || !RT.identityResolved) return '';
  return readScopedDraft(currentScope());
}
function writeDraft(text) {
  const val = String(text || '');
  if (typeof RT !== 'undefined') {
    RT.composerRev = (RT.composerRev || 0) + 1;
    pendingSubmit = null;
    if (!RT.identityResolved) {
      RT.dirtyDraftBeforeLoad = true;
      return;
    }
    writeScopedDraft(currentScope(), val);
    // Legacy key only updated for default scratchpad when storage works;
    // readDraft() NEVER reads bare DRAFT_KEY so drafts cannot leak across projects/windows.
    if (!storageDenied && !((S.status || {}).root) && S.activeSessionId === GUI_DEFAULT_SESSION) {
      try {
        if (text) localStorage.setItem(DRAFT_KEY, text);
        else localStorage.removeItem(DRAFT_KEY);
      } catch (e) { markStorageDenied(); }
    }
  }
}
function clearDraft() { writeDraft(''); }

const UPDATE_DISMISSED_KEY = 'pedacito_update_dismissed';
function readUpdateDismissed() {
  return lsGet(UPDATE_DISMISSED_KEY, null) || null;
}
function writeUpdateDismissed(version) {
  if (version) lsSet(UPDATE_DISMISSED_KEY, version);
  else lsRemove(UPDATE_DISMISSED_KEY);
}
const REMINDER_DISMISSED_KEY = 'pedacito_update_reminder_dismissed_at';
const REMINDER_TTL_MS = 7 * 24 * 3600 * 1000;
function readReminderDismissedAt() {
  return Number(lsGet(REMINDER_DISMISSED_KEY, '0') || 0) || 0;
}
function isReminderDismissed(ts) {
  const t = Number(ts || 0);
  return t > 0 && (Date.now() - t) < REMINDER_TTL_MS;
}
function dismissUpdateReminder() {
  const now = Date.now();
  lsSet(REMINDER_DISMISSED_KEY, String(now));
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
const savedUpdateDismissed = readUpdateDismissed();
const savedMode = lsGet('pedacito_mode', 'auto-route') || 'auto-route';
const savedCreative = lsGet('pedacito_creative', '0') === '1';

const S = {
  status: {},
  statusLoaded: false,
  activeSessionId: ssGet('pedacito_active_session', GUI_DEFAULT_SESSION) || GUI_DEFAULT_SESSION,
  guiSessions: [],
  sessionDrafts: readSessionDrafts(),
  sessionScroll: {},
  pendingScroll: null,
  connLost: false,
  search: { q: '' },
  profile_availability: {},
  memory: null,
  msgs: [], msgTick: 0,
  plan: { path: '', exists: false, text: '', tasks: [] },
  review: null, diff: null, diffRel: '', sel: {}, hsel: {}, editing: false,
  editAfterLoad: false,
  ws: { tab: lsGet('pedacito_ws_tab', 'files') || 'files', files: [],
        indexed: [], indexedSet: null, sig: '', filter: '', truncated: false,
        loading: false, backups: [], backupsAt: 0,
        pages: [], page: '', previewRev: 0,
        targets: null, targetsAt: 0, runPage: '', runRev: 0, runCmd: '',
        runCustom: '', runOut: null, runRunning: false },
  cp: { items: [], head_id: '', loaded: false },
  mode: savedMode,
  creative: savedCreative,
  drafts: {}, attachments: [],
  pinned: [],
  opts: {},
  ui: { diffOpen: false, wsCollapsed: false, termFollow: true, optsOpen: false,
        sessionsOpen: false, sessionQuery: '', sessionHits: null, sessionRecent: [],
        reviewTab: 'diff',
        diffMode: lsGet('pedacito_diff_mode', 'split') || 'split',
        view: 'chat', popout: null, popoutAgents: null, folds: {}, planEditing: false, pendingProfile: null,
        refining: false, previousPrompt: null, switchingProfile: false,
        actionBusy: false, preflightBusy: false, planGenerating: false, planGenFrom: null,
        suggest: null, suggestSeq: 0,
        modeCheck: null, modeConfirm: null, autoAck: null,
        storageDenied: storageDenied,
        steerFailure: null, steeringBusy: false,
        cancelledAttachNotice: '',
        updateDismissed: savedUpdateDismissed,
        reminderDismissedAt: readReminderDismissedAt(),
        reminderChecking: false,
        updateDrawerOpen: false, updateManual: '', updateRunHidden: false },
  peek: null,
  rateLimit: null,
  how: { query: '', answer: null, loading: false, error: '', useModel: true, draft: '' },
  howDrawer: { open: false },
  btw: { open: false, unread: false, busy: false, query: '', answer: null, error: '' },
  prompt: { report: null, reports: [], diff: null, loading: false,
            error: '', compare: '', runId: '' },
  trace: { sid: '', run: '', runs: [], data: null, error: '', loading: false,
           q: '', kind: 'all', seq: 0, liveSeq: 0, reloadTimer: 0, mounted: false,
           collapsed: new Set(), open: new Set() },
  liveAgents: [],
};
S.ui.paletteOpen = false;
S.ui.slashSuggest = null;
S.ui.reviewComments = {};
S.ui.openHunkComment = null;
S.ui.webAlerts = lsGet('pedacito_web_alerts', '0') === '1';
PDC.S = S;
PDC.storageAvailable = () => !storageDenied;

const RT = {
  GUI_DEFAULT_SESSION,
  es: null,
  sessionEpoch: 0,
  composerRev: 0,
  identityResolved: false,
  resolvedIdentity: null,
  dirtyDraftBeforeLoad: false,
  dirtyOptsBeforeLoad: false,
  switchingSession: false,
  scopedAttachments: Object.create(null),
  scopedPinned: Object.create(null),
  pendingAttachReads: new Map(),
  cancelledReadsByScope: Object.create(null),
  rawQueueTexts: new Map(),
  lastJobId: 0,
  lastEndedJob: null,
  handledEndedJobId: 0,
  lastReviewKey: '',
  lastFilesSig: '',
  lastNewRoot: null,
  lastErr: '',
  peeked: '',
  term: null,
  pendingTermText: null,
  termBuf: '',
  termQueued: false,
  termFeed: null,
  adoptNewProject: null,
  loadTraceView: null,
  bindCoreSseHandlers: null,
};

const BASE_DOC_TITLE = document.title || 'pedacito';
let lastAlertPermId = '';
function setTitleAttention(badge) {
  try {
    document.title = badge ? (badge + ' ' + BASE_DOC_TITLE) : BASE_DOC_TITLE;
  } catch (e) {}
}
function sanitizeDesktopBody(body) {
  const raw = String(body || '').replace(/[\r\n]+/g, ' ').trim();
  if (!raw) return '';
  // W020: keep OS desktop notifications free of filesystem paths or secrets.
  if (/(?:\/(?:Users|home|root|etc|var|tmp|mnt|opt|srv)\/|[A-Za-z]:\\|\\\\|\b(?:sk-|ghp_|gho_|xox[baprs]-|AKIA)[A-Za-z0-9_-]+)/i.test(raw)) {
    return '';
  }
  return raw.slice(0, 160);
}
function fireWebNotification(title, body) {
  if (!S.ui.webAlerts || typeof Notification === 'undefined') return;
  if (Notification.permission !== 'granted') return;
  try {
    const safeTitle = sanitizeDesktopBody(title) || 'pedacito';
    const safeBody = sanitizeDesktopBody(body);
    const n = new Notification(safeTitle, { body: safeBody });
    n.onclick = () => { try { window.focus(); } catch (e) {} };
  } catch (e) {}
}
function toggleWebAlerts() {
  if (S.ui.webAlerts) {
    S.ui.webAlerts = false;
    lsSet('pedacito_web_alerts', '0');
    emit();
    return;
  }
  if (typeof Notification === 'undefined') {
    PDC.toast(PDC.t('gui.alerts.unsupported', null, 'Tab-badge alerts enabled (browser Web Notifications unavailable).'));
    S.ui.webAlerts = true;
    lsSet('pedacito_web_alerts', '1');
    emit();
    return;
  }
  if (Notification.permission === 'granted') {
    S.ui.webAlerts = true;
    lsSet('pedacito_web_alerts', '1');
    PDC.toast(PDC.t('gui.alerts.enabled', null, 'Attention notifications enabled.'));
    emit();
    return;
  }
  Notification.requestPermission().then((perm) => {
    S.ui.webAlerts = perm === 'granted';
    lsSet('pedacito_web_alerts', S.ui.webAlerts ? '1' : '0');
    PDC.toast(S.ui.webAlerts
      ? PDC.t('gui.alerts.enabled', null, 'Attention notifications enabled.')
      : PDC.t('gui.alerts.denied', null, 'Browser notification permission was denied.'), !S.ui.webAlerts);
    emit();
  }, () => {});
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) setTitleAttention('');
});

let subs = new Set();
let emitQueued = false;
function emit() {
  if (emitQueued) return;
  emitQueued = true;
  const flush = () => { emitQueued = false; subs.forEach((f) => f()); };
  if (typeof requestAnimationFrame === 'function' && !document.hidden) requestAnimationFrame(flush);
  else setTimeout(flush, 16);
}

const job = () => S.status.job || null;

function setBusy(on) {
  S.ui.actionBusy = !!on;
  if (!on) S.ui.switchingProfile = false;
  emit();
}
PDC.setBusy = setBusy;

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
function termFeed(text) {
  RT.termBuf += text;
  if (!RT.term || RT.termQueued) return;
  RT.termQueued = true;
  requestAnimationFrame(() => { RT.termQueued = false; if (RT.term && RT.termBuf) { RT.term.write(RT.termBuf); RT.termBuf = ''; } });
}
RT.termFeed = termFeed;

// ------------------------------------------------------------- run modes ------
const PLAN_HINT = 'Generates or updates PLAN.md without editing code yet.';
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
OPTS.plan = OPTS.auto.filter((o) => o.k !== 'plan_only');
OPTS.how = [];
if (!MODES[S.mode]) S.mode = 'auto-route';
if (S.mode === 'how') S.howDrawer.open = true;
function loadScopedOpts(identity) {
  const out = {};
  if (!identity) return out;
  const map = safeJsonMap(lsGet(SCOPED_OPTS_KEY, '{}'));
  Object.keys(OPTS).forEach((m) => {
    const k = scopeKey({ ...identity, mode: m });
    const entry = map[k];
    if (entry && typeof entry === 'object' && !Array.isArray(entry)) {
      out[m] = { ...entry };
    }
  });
  return out;
}
function saveScopedOpts(identity, optsObj) {
  if (!identity) return;
  const map = safeJsonMap(lsGet(SCOPED_OPTS_KEY, '{}'));
  Object.keys(OPTS).forEach((m) => {
    const k = scopeKey({ ...identity, mode: m });
    const val = optsObj && optsObj[m];
    if (val && typeof val === 'object' && !Array.isArray(val) && Object.keys(val).length) {
      map[k] = { ...val };
    } else {
      delete map[k];
    }
  });
  lsSet(SCOPED_OPTS_KEY, JSON.stringify(pruneScopedMap(map)));
}
function opt(mode, k) {
  const o = (S.opts[mode] = S.opts[mode] || {});
  if (!(k in o)) {
    const d = OPTS[mode].filter((x) => x.k === k)[0];
    o[k] = d ? d.def : '';
  }
  return o[k];
}
function saveOpts() {
  if (!RT.identityResolved || !RT.resolvedIdentity) {
    RT.dirtyOptsBeforeLoad = true;
    return;
  }
  saveScopedOpts(RT.resolvedIdentity, S.opts);
}

// ---- origin & pending attachment/voice ownership helpers (N3, I1) ----------
function captureComposerOrigin() {
  const id = RT.resolvedIdentity || scopeIdentityOf(S.status, S.activeSessionId);
  return {
    epoch: RT.sessionEpoch,
    composerRev: RT.composerRev,
    session: String(S.activeSessionId || GUI_DEFAULT_SESSION),
    root: String((S.status && S.status.root) || ''),
    thread: String((S.status && S.status.active_thread_id) || ''),
    mode: String(S.mode || 'auto-route'),
    scopeKey: threadScopeKey(id),
  };
}
function isComposerOriginMatch(origin) {
  if (!origin) return false;
  return origin.epoch === RT.sessionEpoch
    && origin.composerRev === RT.composerRev
    && origin.session === String(S.activeSessionId || GUI_DEFAULT_SESSION)
    && origin.root === String((S.status && S.status.root) || '')
    && origin.thread === String((S.status && S.status.active_thread_id) || '')
    && origin.mode === String(S.mode || 'auto-route');
}
function registerPendingAttach(seq, info) {
  RT.pendingAttachReads.set(seq, info);
}
function unregisterPendingAttach(seq) {
  RT.pendingAttachReads.delete(seq);
}
function cancelPendingAttachments(forScopeKey) {
  const cancelled = [];
  RT.pendingAttachReads.forEach((info, seq) => {
    if (!forScopeKey || !info || info.scopeKey === forScopeKey) {
      if (info) {
        info.cancelled = true;
        if (info.reader && info.reader.readyState === 1) {
          try { info.reader.abort(); } catch (e) {}
        }
        if (info.name) cancelled.push(info.name);
        const sk = info.scopeKey || forScopeKey;
        if (sk && info.name) {
          const list = RT.cancelledReadsByScope[sk] || [];
          if (list.indexOf(info.name) < 0) list.push(info.name);
          RT.cancelledReadsByScope[sk] = list;
        }
      }
      RT.pendingAttachReads.delete(seq);
    }
  });
  return cancelled;
}
function consumeCancelledAttachNotice() {
  const msg = S.ui.cancelledAttachNotice || '';
  if (msg) { S.ui.cancelledAttachNotice = ''; emit(); }
  return msg;
}

// --------------------------------------------------------------- actions ------
let refreshInFlight = null, refreshPending = false, refreshNeedFull = false;
function refreshState(opts) {
  if (opts && opts.full) refreshNeedFull = true;
  if (refreshInFlight) { refreshPending = true; return refreshInFlight; }
  const lite = !refreshNeedFull && !!RT.es && RT.es.readyState === 1;
  refreshNeedFull = false;
  const epoch = RT.sessionEpoch;
  refreshInFlight = PDC.api(lite ? '/api/state?lite=1' : '/api/state')
    .then((s) => {
      if (epoch !== RT.sessionEpoch) return;
      if (s && s._status === 404 && S.activeSessionId !== GUI_DEFAULT_SESSION) {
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

function adoptNewProject(root) {
  if (!root) return;
  RT.lastNewRoot = root;
  const el = document.getElementById('path');
  if (el && document.activeElement !== el) el.value = root;
  if (S.mode === 'new') {
    S.mode = 'task';
    try { localStorage.setItem('pedacito_mode', 'task'); } catch (e) { markStorageDenied(); }
  }
  S.ui.optsOpen = false;
  emit();
  refreshState();
  setTimeout(() => { const ta = $('input'); if (ta) ta.focus(); }, 30);
}
RT.adoptNewProject = adoptNewProject;
RT.bindCoreSseHandlers = function bindCoreSseHandlers(on) {
  on('hardware', (ev) => PDC.setMemory(ev.memory));
  on('job', (e) => {
    if (e && e.state === 'start') {
      if (!e.job || !RT.lastEndedJob || e.job !== RT.lastEndedJob.id) RT.lastEndedJob = null;
    }
    if (e && e.state === 'end') {
      RT.lastEndedJob = {
        id: e.job || 0,
        terminal_status: e.terminal_status || '',
        error: e.error || '',
      };
      if (e.kind === 'new' && e.project_root) adoptNewProject(e.project_root);
    }
    refreshState();
  });
};

function resolveTerminalStatus(s, prevJob) {
  if (!s || typeof s !== 'object') return 'done';
  const refId = RT.lastJobId || (RT.lastEndedJob && RT.lastEndedJob.id) || 0;
  const ended = (!s.job && RT.lastEndedJob && (!RT.lastEndedJob.id || !refId || RT.lastEndedJob.id === refId))
    ? RT.lastEndedJob : null;
  const raw = String(
    s.terminal_status
    || (ended && ended.terminal_status)
    || (s.last_turn_failure && s.last_turn_failure.terminal_status)
    || ''
  ).trim().toLowerCase();
  if (raw) {
    if (raw === 'canceled' || raw === 'stopped') return 'cancelled';
    if (raw === 'error' || raw === 'budget' || raw === 'budget_exceeded') return 'failed';
    if (raw === 'failed' || raw === 'cancelled' || raw === 'partial' || raw === 'blocked') return raw;
    if (raw === 'done' || raw === 'completed' || raw === 'success' || raw === 'ok') {
      if (!s.error && !s.last_job_error && !(ended && ended.error)
          && !(prevJob && prevJob.cancelled) && !s.cancelled && s.last_job_done !== false) return 'done';
    }
  }
  if ((prevJob && prevJob.cancelled) || s.cancelled) return 'cancelled';
  if (s.error || s.last_job_error || (ended && ended.error)) return 'failed';
  if (s.last_job_done === false) return 'failed';
  return 'done';
}

function terminalStatusAlert(termStatus) {
  const es = PDC.lang === 'es';
  if (termStatus === 'failed') {
    return {
      title: PDC.t('gui.alerts.job_failed', null, 'Pedacito: Run failed'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'cancelled') {
    return {
      title: PDC.t('gui.alerts.job_cancelled', null, es ? 'Pedacito: Ejecuci\u00f3n detenida' : 'Pedacito: Run stopped'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'partial') {
    return {
      title: PDC.t('gui.alerts.job_partial', null, es ? 'Pedacito: Ejecuci\u00f3n parcial' : 'Pedacito: Run partial'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'blocked') {
    return {
      title: PDC.t('gui.alerts.job_blocked', null, es ? 'Pedacito: Ejecuci\u00f3n bloqueada' : 'Pedacito: Run blocked'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  return {
    title: PDC.t('gui.alerts.job_done', null, 'Pedacito: Run finished'),
    badge: '\u25CF',
    nonSuccess: false,
  };
}

function _saveScopeState(id) {
  if (!id) return;
  const sk = threadScopeKey(id);
  const draftVal = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
  writeScopedDraft({ ...id, mode: S.mode }, draftVal);
  RT.scopedAttachments[sk] = (S.attachments || []).filter((a) => a && !a._pending).map((a) => ({ ...a }));
  RT.scopedPinned[sk] = (S.pinned || []).map((p) => ({ ...p }));
}

function _hydrateScopeState(id, overrideDraft) {
  const sk = threadScopeKey(id);
  S.opts = loadScopedOpts(id);
  S.attachments = (RT.scopedAttachments[sk] || []).map((a) => ({ ...a }));
  S.pinned = (RT.scopedPinned[sk] || []).map((p) => ({ ...p }));
  const cancelled = RT.cancelledReadsByScope[sk];
  if (Array.isArray(cancelled) && cancelled.length) {
    delete RT.cancelledReadsByScope[sk];
    const es = PDC.lang === 'es';
    S.ui.cancelledAttachNotice = es
      ? 'Se cancel\u00f3 la lectura pendiente al cambiar de proyecto/conversaci\u00f3n: ' + cancelled.join(', ')
      : 'Pending attachment read was cancelled when switching away: ' + cancelled.join(', ');
  } else {
    S.ui.cancelledAttachNotice = '';
  }
  const restored = overrideDraft !== undefined && overrideDraft !== null
    ? String(overrideDraft)
    : readScopedDraft({ ...id, mode: S.mode });
  S.drafts = restored ? { [S.mode]: restored } : {};
  if (inputEl) inputEl.value = restored;
}

function applyStatus(s) {
  const prev = S.status;
  // WP-9102 / Phase A fix: routine `/api/state?lite=1` polls omit static
  // catalogs (`calibration`, `profile_catalog`, `persona_packs`) and send
  // compact hashes instead. Preserve the last full catalogs on `S.status` so
  // hosted badges, calibration states, and vision checks are never wiped to `{}`
  // on the next lite poll; trigger one full refresh only if a hash changed.
  let needFullForHash = false;
  if (s && typeof s === 'object') {
    if (s.calibration === undefined) {
      if (prev && prev.calibration !== undefined) {
        s.calibration = prev.calibration;
        if (s.calibration_hash && prev.calibration_hash && s.calibration_hash !== prev.calibration_hash) {
          needFullForHash = true;
        }
      } else if (s.calibration_hash) {
        needFullForHash = true;
      }
    }
    if (s.profile_catalog === undefined && prev && prev.profile_catalog !== undefined) {
      s.profile_catalog = prev.profile_catalog;
    }
    if (s.persona_packs === undefined) {
      if (prev && prev.persona_packs !== undefined) {
        s.persona_packs = prev.persona_packs;
        if (s.persona_packs_hash && prev.persona_packs_hash && s.persona_packs_hash !== prev.persona_packs_hash) {
          needFullForHash = true;
        }
      } else if (s.persona_packs_hash) {
        needFullForHash = true;
      }
    }
  }
  if (prev && prev.job && s && s.job && prev.job.id === s.job.id && prev.job.cancelled) {
    if (!s.job.cancelled && prev.job._localCancelledAt && (Date.now() - prev.job._localCancelledAt) < 5000) {
      s.job.cancelled = true;
      s.job.cancelled_at = prev.job.cancelled_at;
      s.job._localCancelledAt = prev.job._localCancelledAt;
    } else if (s.job.cancelled && !s.job.cancelled_at && prev.job.cancelled_at) {
      s.job.cancelled_at = prev.job.cancelled_at;
    }
  }
  S.status = s;
  S.statusLoaded = true;
  const nextId = scopeIdentityOf(s, S.activeSessionId);
  const prevId = RT.resolvedIdentity;
  const idChanged = !prevId
    || prevId.workspace !== nextId.workspace
    || prevId.session !== nextId.session
    || prevId.thread !== nextId.thread;

  if (!RT.identityResolved) {
    RT.identityResolved = true;
    RT.resolvedIdentity = nextId;
    RT.switchingSession = false;
    const loadedOpts = loadScopedOpts(nextId);
    if (RT.dirtyOptsBeforeLoad) {
      Object.keys(S.opts || {}).forEach((m) => {
        loadedOpts[m] = Object.assign({}, loadedOpts[m] || {}, S.opts[m] || {});
      });
      S.opts = loadedOpts;
      saveScopedOpts(nextId, S.opts);
    } else {
      S.opts = loadedOpts;
    }
    RT.dirtyOptsBeforeLoad = false;
    if (RT.dirtyDraftBeforeLoad) {
      const typed = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
      S.drafts[S.mode] = typed;
      writeScopedDraft({ ...nextId, mode: S.mode }, typed);
      RT.dirtyDraftBeforeLoad = false;
    } else {
      _hydrateScopeState(nextId);
    }
  } else if (idChanged) {
    let carry = null;
    if (RT.pendingCarryDraft && RT.pendingCarryDraft.targetRoot === (s.root || '')) {
      carry = RT.pendingCarryDraft.text;
      RT.pendingCarryDraft = null;
    }
    if (!RT.switchingSession && prevId) {
      _saveScopeState(prevId);
      cancelPendingAttachments(threadScopeKey(prevId));
    }
    RT.switchingSession = false;
    RT.composerRev++;
    pendingSubmit = null;
    RT.resolvedIdentity = nextId;
    S.ui.modeCheck = null;
    S.ui.modeConfirm = null;
    S.ui.autoAck = null;
    S.ui.steerFailure = null;
    S.ui.previousPrompt = null;
    S.ui.suggest = null;
    S.ui.slashSuggest = null;
    _hydrateScopeState(nextId, carry);
  }
  if (PDC.syncSettingsFromState) PDC.syncSettingsFromState(s);
  if (Array.isArray(s.gui_sessions)) S.guiSessions = s.gui_sessions;
  syncPermissionModal(s);
  if (prev.active_thread_id && s.active_thread_id && s.active_thread_id !== prev.active_thread_id) {
    S.msgs = [];
    S.msgTick++;
  }
  if (Array.isArray(s.messages)) reconcileMessages(s.messages);
  else if (typeof s.messages_count === 'number'
      && (s.messages_count > S.msgs.length || (s.messages_count === 0 && S.msgs.length))) {
    refreshState({ full: true });
  }
  if (s.error && s.error !== RT.lastErr && !s.job) PDC.toast(s.error.split('\n')[0], true);
  RT.lastErr = s.error || '';
  const rkey = s.review ? s.review.id + ':' + s.review.outcome : '';
  if (!s.review || !s.review.pending) {
    S.editing = false;
    S.editAfterLoad = false;
    S.ui.editDraft = null;
    S.ui.editError = '';
  }
  if (rkey !== RT.lastReviewKey) { RT.lastReviewKey = rkey; loadReview(); }
  const j = s.job;
  if (j && j.id) {
    if (RT.lastEndedJob && RT.lastEndedJob.id && RT.lastEndedJob.id !== j.id) RT.lastEndedJob = null;
    if (RT.handledEndedJobId === j.id) RT.handledEndedJobId = 0;
  }
  if ((s.root || '') !== (prev.root || '')) {
    RT.lastEndedJob = null;
    RT.handledEndedJobId = 0;
  }
  if (S.rateLimit && j && j.id !== S.rateLimit.jobId) S.rateLimit = null;
  if (s.new_project_root && s.new_project_root !== RT.lastNewRoot) {
    if (RT.lastNewRoot === null) RT.lastNewRoot = s.new_project_root;
    else if (!j) adoptNewProject(s.new_project_root);
  }
  if (s.plan) applyPlanPayload(s.plan);
  else if (j && (j.kind === 'auto' || j.kind === 'task')) loadPlan();
  if (j && j.id !== RT.lastJobId) loadPlan();
  const endedJobId = RT.lastJobId || (RT.lastEndedJob && RT.lastEndedJob.id) || 0;
  const justEnded = !j && (
    RT.lastJobId > 0
    || (RT.lastEndedJob && RT.lastEndedJob.id && RT.lastEndedJob.id !== RT.handledEndedJobId)
  );
  const endedTermStatus = justEnded ? resolveTerminalStatus(s, prev && prev.job) : '';
  const endedAlert = endedTermStatus ? terminalStatusAlert(endedTermStatus) : null;
  if (justEnded) {
    if (endedJobId) RT.handledEndedJobId = endedJobId;
    if (!s.error && (endedTermStatus === 'failed' || endedTermStatus === 'partial' || endedTermStatus === 'blocked')) {
      PDC.toast(endedAlert.title, true);
    }
  }
  if (document.hidden) {
    if (s.pending_permission && s.pending_permission.id !== lastAlertPermId) {
      lastAlertPermId = s.pending_permission.id || 'perm';
      setTitleAttention('\u26A0');
      fireWebNotification(
        PDC.t('gui.alerts.perm_title', null, 'Pedacito: Permission needed'),
        PDC.t('gui.alerts.perm_body', null, PDC.lang === 'es' ? 'Abre la pesta\u00f1a para revisar.' : 'Open the tab to review.')
      );
    } else if (justEnded && endedAlert) {
      setTitleAttention(endedAlert.badge);
      fireWebNotification(
        endedAlert.title,
        endedAlert.nonSuccess
          ? PDC.t('gui.alerts.open_tab_details', null, PDC.lang === 'es' ? 'Abre Pedacito para ver los detalles.' : 'Open Pedacito to view details.')
          : ''
      );
    }
  }
  if (justEnded) {
    collapseDone(); loadPlan(); loadReview();
    if (S.ws.tab === 'files') loadFiles();
    if (S.ws.tab === 'backups') loadBackups();
    if (S.ws.tab === 'preview') loadPreview(true);
    if (S.ws.tab === 'runner') loadRunnerTargets(true);
    if (S.ws.tab === 'checkpoints') loadCheckpoints(true);
    if (S.ws.tab === 'prompt') loadPromptReport(true);
  }
  if (!j && S.ui.planGenerating && !S.ui.planGenFrom) {
    S.ui.planGenerating = false;
    S.ui.planGenFrom = null;
  }
  if (justEnded && S.ui.planGenerating) {
    S.ui.planGenerating = false;
    S.ui.planGenFrom = null;
  }
  RT.lastJobId = j ? j.id : 0;
  if ((s.root || '') !== (prev.root || '')) {
    loadPreview();
    S.ws.targets = null; S.ws.runOut = null;
    S.prompt.report = null; S.prompt.reports = []; S.prompt.diff = null;
    S.prompt.error = ''; S.prompt.compare = ''; S.prompt.runId = '';
    loadRunnerTargets(true);
    S.cp.loaded = false;
    loadCheckpoints(true);
    if (S.ws.tab === 'prompt' && s.root) loadPromptReport(true);
  }
  if ((s.files_sig || '') !== RT.lastFilesSig) {
    RT.lastFilesSig = s.files_sig || '';
    if (S.ws.tab === 'files' && s.root) loadFiles();
    if (S.ws.tab === 'preview' && s.root) loadPreview(true);
    if (S.ws.tab === 'runner' && s.root) { loadRunnerTargets(true); S.ws.runRev++; emit(); }
  }
  if (S.ui.pendingProfile !== null && (s.profile === S.ui.pendingProfile
      || (S.ui.pendingProfile === '' && s.profile === s.default_profile))) S.ui.pendingProfile = null;
  if (typeof s.gui_theme === 'string' && s.gui_theme && s.gui_theme !== lastServerTheme) {
    const local = lsGet('pedacito_theme', 'slate') || 'slate';
    const follow = lastServerTheme === null ? local === 'slate' : true;
    if (follow) applyTheme(s.gui_theme, false);
    lastServerTheme = s.gui_theme;
    if (s.gui_high_contrast === true) loadActiveTheme();
  }
  if (s.gui_high_contrast !== lastServerHighContrast) {
    lastServerHighContrast = s.gui_high_contrast;
    loadActiveTheme();
  }
  if (s.needs_setup && !ssGet('pedacito_setup_shown', '')) {
    ssSet('pedacito_setup_shown', '1');
    callSettings();
  }
  if (needFullForHash && !RT.catalogRefreshPending) {
    RT.catalogRefreshPending = true;
    setTimeout(() => {
      RT.catalogRefreshPending = false;
      refreshState({ full: true });
    }, 0);
  }
  emit();
}

function eventsUrl(seq) {
  const sid = S.activeSessionId && S.activeSessionId !== GUI_DEFAULT_SESSION
    ? 'session_id=' + encodeURIComponent(S.activeSessionId) + '&' : '';
  return '/events?' + sid + 'since=' + seq;
}

// ---- GUI tabs: switch, open, close, sidebar (WP-5402) ----
function switchGuiSession(sid, opts) {
  const next = String(sid || GUI_DEFAULT_SESSION);
  const prev = S.activeSessionId || GUI_DEFAULT_SESSION;
  if (next === prev) return;
  const prevId = RT.resolvedIdentity || scopeIdentityOf(S.status, prev);
  if (!opts || opts.keep !== false) {
    const msgs = $('messages');
    S.sessionDrafts[prev] = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
    S.sessionScroll[prev] = msgs ? msgs.scrollTop : 0;
    persistSessionDrafts();
    _saveScopeState(prevId);
  }
  cancelPendingAttachments(threadScopeKey(prevId));
  if (RT.snapshotAbort) { try { RT.snapshotAbort.abort(); } catch (e) {} RT.snapshotAbort = null; }
  if (RT.es) { try { RT.es.close(); } catch (e) {} RT.es = null; }
  if (RT._openStreams && RT._openStreams.size) {
    RT._openStreams.forEach((es) => { try { es.close(); } catch (e) {} });
    RT._openStreams.clear();
  }
  RT.sessionEpoch++;
  RT.composerRev++;
  pendingSubmit = null;
  RT.switchingSession = true;
  RT.identityResolved = false;
  RT.resolvedIdentity = null;
  RT.dirtyDraftBeforeLoad = false;
  RT.dirtyOptsBeforeLoad = false;
  RT.lastJobId = 0;
  RT.lastEndedJob = null;
  RT.handledEndedJobId = 0;
  S.activeSessionId = next;
  ssSet('pedacito_active_session', next);
  S.ui.pendingProfile = null;
  S.ui.modeCheck = null;
  S.ui.modeConfirm = null;
  S.ui.autoAck = null;
  S.ui.steerFailure = null;
  S.ui.previousPrompt = null;
  S.ui.suggest = null;
  S.ui.slashSuggest = null;
  S.ui.cancelledAttachNotice = '';
  S.drafts = {};
  S.attachments = [];
  S.pinned = [];
  S.opts = {};
  if (inputEl) inputEl.value = '';
  S.peek = null;
  RT.peeked = '';
  S.msgs = []; S.msgTick++;
  S.rateLimit = null;
  S.pendingScroll = { sid: next, top: S.sessionScroll[next] || 0 };
  // GUI-03: load the fresh snapshot (which reconnects the SSE stream at the
  // right seq) instead of `connect(0)` + `refreshState({ full: true });`
  loadSnapshot();
  emit();
}

function newGuiSession() {
  PDC.api('/api/gui/sessions/new', {}).then((j) => {
    if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not open a new tab.', true); return; }
    const newSid = j.session_id || (j.session && j.session.id);
    S.guiSessions = j.sessions || S.guiSessions;
    if (!newSid) { PDC.toast('Could not open a new tab.', true); return; }
    switchGuiSession(newSid);
  });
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
          ${rows.map((row) => html`
            <${SessionTabItem} key=${row.session_id} row=${row} active=${row.session_id === S.activeSessionId}
                               onSwitch=${switchGuiSession} onClose=${closeGuiSession} />`)}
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

async function switchProfile(name) {
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId || GUI_DEFAULT_SESSION;
  S.ui.pendingProfile = name;
  S.ui.switchingProfile = true;
  emit();
  try {
    const j = await PDC.api('/api/profile', { profile: name });
    if (epoch !== RT.sessionEpoch || sid !== (S.activeSessionId || GUI_DEFAULT_SESSION)) return;
    if (!j.ok) {
      S.ui.pendingProfile = null;
      PDC.toast(j.detail || 'could not switch profile', true);
    } else {
      S.ui.pendingProfile = null;
      PDC.toast('Profile: ' + (name || 'default'));
    }
  } catch (e) {
    if (epoch === RT.sessionEpoch) S.ui.pendingProfile = null;
    PDC.toast('Could not switch profile.', true);
  } finally {
    setBusy(false);
    S.ui.switchingProfile = false;
    if (epoch === RT.sessionEpoch) await refreshState();
    emit();
  }
}

const THINKING_LEVEL_FALLBACKS = {
  default: 'Default', off: 'Off', on: 'On',
  low: 'Low', medium: 'Medium', high: 'High', xhigh: 'xHigh',
};
function thinkingLevelLabel(level) {
  const key = String(level || '').trim().toLowerCase();
  return PDC.t('gui.thinking.level.' + key, null, THINKING_LEVEL_FALLBACKS[key] || key);
}
function setThinkingLevel(level) {
  const sid = S.activeSessionId || GUI_DEFAULT_SESSION;
  PDC.api('/api/thinking', { level: level, session_id: sid, persist: false }).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.thinking.err_set', null, 'Could not change thinking level.'), true);
      refreshState();
      return;
    }
    S.status.thinking_level = j.thinking_level || level;
    S.status.thinking_effective = j.thinking_effective || j.thinking_level || level;
    if (j.thinking_spec) S.status.thinking_spec = j.thinking_spec;
    S.status.disable_thinking = !!j.disable_thinking;
    S.status.reasoning_effort = j.reasoning_effort || 'default';
    emit();
    const chosen = j.thinking_effective || j.thinking_level || level;
    const lbl = thinkingLevelLabel(chosen);
    const msg = j.clamped
      ? PDC.t('gui.thinking.clamped_toast',
          { level: lbl, max: thinkingLevelLabel(j.max_thinking_level || chosen) },
          'Thinking: ' + lbl + ' (clamped to max_thinking_level: ' + thinkingLevelLabel(j.max_thinking_level || chosen) + ')')
      : PDC.t('gui.thinking.set_toast', { level: lbl }, 'Thinking: ' + lbl + ' (this tab only)');
    PDC.toast(j.ui_hint ? (msg + ' \u2014 ' + j.ui_hint) : msg);
    refreshState();
  });
}

function clearHow() {
  S.how.query = '';
  S.how.answer = null;
  S.how.error = '';
  S.how.loading = false;
  S.how.draft = '';
  emit();
}
function showManualCopyModal(text, prevFocus) {
  const es = PDC.lang === 'es';
  const ta = h('textarea', {
    readonly: true,
    rows: '6',
    spellcheck: false,
    class: 'mono grow',
    style: 'width:100%;min-height:110px;',
    value: text,
  });
  const note = h('p', {
    class: 'muted small-text',
    style: 'margin:0 0 8px',
    text: es
      ? 'El portapapeles del navegador fue denegado. Selecciona y copia el texto manualmente (Ctrl/Cmd+C).'
      : 'Clipboard access was denied. Select and copy the text manually (Ctrl/Cmd+C).',
  });
  PDC.modal(
    es ? 'Copiar texto manualmente' : 'Copy text manually',
    h('div', {}, note, ta),
    [{ label: PDC.t('common.close', null, 'Close'), primary: true }],
    {
      wide: true,
      onClose: () => {
        try { if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus(); } catch (e) {}
      },
    }
  );
  setTimeout(() => { try { ta.focus(); ta.select(); } catch (e) {} }, 25);
}

function fallbackCopy(text, prevFocus) {
  const ta = h('textarea', {
    value: text,
    readonly: true,
    style: 'position:fixed;left:-9999px;top:0;opacity:0',
  });
  document.body.appendChild(ta);
  let ok = false;
  try {
    ta.focus();
    ta.select();
    if (typeof ta.setSelectionRange === 'function') ta.setSelectionRange(0, String(text || '').length);
    ok = document.execCommand('copy') === true;
  } catch (e) {
    ok = false;
  }
  ta.remove();
  try { if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus(); } catch (e) {}
  if (ok) {
    PDC.toast(PDC.t('gui.copy.done', null, 'Copied to the clipboard.'));
    return true;
  }
  const es = PDC.lang === 'es';
  PDC.toast(es
    ? 'No se pudo copiar al portapapeles; selecciona el texto manualmente.'
    : 'Copy failed; select the text manually.', true);
  showManualCopyModal(text, prevFocus);
  return false;
}

function copyText(text) {
  const val = String(text == null ? '' : text);
  const prevFocus = document.activeElement;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    return navigator.clipboard.writeText(val).then(
      () => {
        PDC.toast(PDC.t('gui.copy.done', null, 'Copied to the clipboard.'));
        return true;
      },
      () => fallbackCopy(val, prevFocus)
    );
  }
  return Promise.resolve(fallbackCopy(val, prevFocus));
}
function openSetting(name) {
  if (name === 'default_profile') { callSettings({ tab: 'profiles' }); return; }
  callSettings({ tab: 'all', search: name });
}

function handleSideCommand(rawText) {
  const text = String(rawText || '').trim();
  const btwCmd = /^\/btw(?:\s+([\s\S]*))?$/i.exec(text);
  if (btwCmd) {
    S.drafts[S.mode] = '';
    if (inputEl) inputEl.value = '';
    clearDraft();
    const arg = (btwCmd[1] || '').trim();
    if (!arg) btwToggle();
    else if (arg.toLowerCase() === 'clear') btwClear();
    else askBtw(arg);
    emit();
    return true;
  }
  const howCmd = /^\/how(?:\s+([\s\S]*))?$/i.exec(text);
  if (howCmd) {
    S.drafts[S.mode] = '';
    if (inputEl) inputEl.value = '';
    clearDraft();
    const question = (howCmd[1] || '').trim();
    helpOpen();
    if (question) askHow(question);
    emit();
    return true;
  }
  return false;
}

let sendSeq = 0;
let sendInFlight = null;
let pendingSubmit = null;

function pendingSubmitSignature(capturedScope, capturedRev, forceAuto, body) {
  const sigAttachments = (body.attachments || []).map((a) => (
    a && a.kind === 'image'
      ? { kind: a.kind, name: a.name, mime: a.mime, bytes: a.bytes, b64Len: (a.data_b64 || '').length, b64Head: (a.data_b64 || '').slice(0, 64) }
      : a
  ));
  return JSON.stringify({
    scope: scopeKey(capturedScope),
    rev: capturedRev,
    forceAuto: !!forceAuto,
    body: Object.assign({}, body, { attachments: sigAttachments }),
  });
}

function deliverSteer(text) {
  if (!text || S.ui.steeringBusy) return Promise.resolve(false);
  const capturedScope = currentScope();
  const capturedEpoch = RT.sessionEpoch;
  const capturedRev = RT.composerRev;
  S.ui.steeringBusy = true;
  emit();
  return PDC.api('/api/steer', { text: text }).then((r) => {
    if (r && r.ok) {
      clearScopedDraft(capturedScope);
      if (RT.sessionEpoch === capturedEpoch && RT.composerRev === capturedRev) {
        S.drafts[S.mode] = '';
        if (inputEl) inputEl.value = '';
      }
      S.ui.steerFailure = null;
      PDC.toast(PDC.t('gui.composer.steer_delivered', null, 'Steering note delivered.'));
      return true;
    }
    const detail = (r && r.detail) || PDC.t('gui.composer.steer_failed', null, 'Steering note was not delivered.');
    S.ui.steerFailure = {
      text: text,
      detail: detail,
      jobEnded: !(S.status && S.status.job),
      epoch: RT.sessionEpoch,
    };
    PDC.toast(detail, true);
    return false;
  }, () => {
    const detail = PDC.t('errors.connection_failed', null, 'Could not reach the server.');
    S.ui.steerFailure = {
      text: text,
      detail: detail,
      jobEnded: !(S.status && S.status.job),
      epoch: RT.sessionEpoch,
    };
    PDC.toast(detail, true);
    return false;
  }).finally(() => {
    S.ui.steeringBusy = false;
    emit();
  });
}

function retrySteer() {
  const f = S.ui.steerFailure;
  const note = (f && f.text) || (S.drafts[S.mode] || '').trim();
  if (!note) { S.ui.steerFailure = null; emit(); return; }
  S.drafts[S.mode] = note;
  if (inputEl) inputEl.value = note;
  const j = S.status && S.status.job;
  if (j && j.kind === 'task' && S.status.allow_steering) {
    deliverSteer(note);
  } else {
    S.ui.steerFailure = null;
    emit();
    send();
  }
}

async function send(forceAuto) {
  const s = S.status, j = s.job;
  const text = (S.drafts[S.mode] || '').trim();
  if (handleSideCommand(text)) return;
  if (j) {
    if (!text) return;
    if (j.kind === 'task' && s.allow_steering) {
      await deliverSteer(text);
    }
    return;
  }
  if (sendInFlight) return;
  if ((S.attachments || []).some((a) => a && a._pending)) {
    PDC.toast(PDC.t('gui.attach.pending', null, 'Wait for attachments to finish loading.'), true);
    return;
  }
  if (!text && !S.attachments.length && !(S.mode === 'auto' && opt('auto', 'plan_file'))) {
    PDC.toast('Type something first.', true);
    return;
  }

  let effectiveMode = S.mode;
  let forceAskInScratchpad = false;
  if (!s.root && effectiveMode === 'auto-route') {
    if (looksLikeScratchpadEdit(text)) {
      const choice = await askScratchpadProjectChoice(S.drafts[S.mode] || text);
      if (choice === 'ask') {
        forceAskInScratchpad = true;
      } else {
        return;
      }
    }
  } else if (!s.root && (effectiveMode === 'task' || effectiveMode === 'auto' || effectiveMode === 'plan')) {
    await askScratchpadProjectChoice(S.drafts[S.mode] || text);
    return;
  }

  const needsProject = effectiveMode !== 'new' && effectiveMode !== 'explain' && effectiveMode !== 'how' && effectiveMode !== 'auto-route';
  if (needsProject && !s.root) { PDC.toast('Open a project first.', true); return; }
  if (effectiveMode === 'new' && !(opt('new', 'project') || '').trim()) {
    PDC.toast('Choose a target directory for the new project.', true); return;
  }

  const targetProfile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (s.profile || '');
  const wireAttachments = (S.attachments || []).map(wireAttachmentItem);
  const imageAttachments = wireAttachments.filter((a) => a && a.kind === 'image');
  if (imageAttachments.length) {
    const vis = profileSupportsVision(s, targetProfile);
    if (!vis.ok) {
      const es = PDC.lang === 'es';
      PDC.toast(es
        ? 'El perfil "' + (vis.profile || vis.model || 'actual') + '" es solo de texto y no admite im\u00e1genes. Cambia a un perfil con visi\u00f3n o quita las im\u00e1genes.'
        : 'Profile "' + (vis.profile || vis.model || 'current') + '" is text-only and does not support images. Switch to a vision-capable profile or remove the image attachments.', true);
      return;
    }
  }

  const runMode = forceAskInScratchpad
    ? 'explain'
    : ((!s.root && effectiveMode === 'auto-route' && !text && wireAttachments.length) ? 'explain' : MODES[effectiveMode].run);
  const body = { mode: runMode, text: text, attachments: wireAttachments };
  OPTS[effectiveMode].forEach((d) => { body[d.k] = opt(effectiveMode, d.k); });
  if (S.pinned.length && (effectiveMode === 'task' || effectiveMode === 'auto'
                          || effectiveMode === 'explain' || effectiveMode === 'auto-route'
                          || effectiveMode === 'plan')) {
    body.pinned = S.pinned.map((p) => p.insert || p.label)
      .filter(Boolean).map((item) => String(item).replace(/^@/, '').replace(/^"([\s\S]*)"$/, '$1'));
  }
  if (effectiveMode === 'task' || effectiveMode === 'auto' || effectiveMode === 'new'
      || effectiveMode === 'auto-route') body.creative = !!S.creative;
  if (effectiveMode === 'task') {
    const ap = body.hybrid ? (body.architect_provider || s.architect_provider || '') : '';
    if (body.hybrid && !ap) { PDC.toast('Pick an Architect profile in Options first.', true); return; }
    body.architect_provider = ap;
    body.architect_model = ap ? ((s.profile_models || {})[ap] || '') : '';
  }
  body.profile = targetProfile;
  if (effectiveMode === 'plan') { body.plan_only = true; body.apply = false; }
  if (effectiveMode === 'auto') {
    body.plan_only = !!body.plan_only;
    body.apply = !body.plan_only;
  }

  const payloadBytes = estimateJsonBytes(body);
  if (payloadBytes > MAX_GUI_BODY_BYTES) {
    const es = PDC.lang === 'es';
    PDC.toast(es
      ? 'La solicitud supera el l\u00edmite de 60 MiB. Reduce el tama\u00f1o o n\u00famero de adjuntos.'
      : 'Request payload exceeds the 60 MiB limit. Reduce attachment size or count.', true);
    return;
  }

  const capturedScope = currentScope();
  const capturedEpoch = RT.sessionEpoch;
  const capturedRev = RT.composerRev;
  const capturedScopeKey = scopeKey(capturedScope);
  const baseSig = pendingSubmitSignature(capturedScope, capturedRev, forceAuto, body);
  const pendingMatch = pendingSubmit
    && pendingSubmit.scope === capturedScopeKey
    && pendingSubmit.rev === capturedRev
    && pendingSubmit.baseSig === baseSig;
  const idempotencyKey = pendingMatch
    ? pendingSubmit.key
    : ('gui-' + Date.now() + '-' + (++sendSeq) + '-' + Math.random().toString(36).slice(2, 8));
  body.idempotency_key = idempotencyKey;
  sendInFlight = { token: idempotencyKey, epoch: RT.sessionEpoch };
  S.ui.preflightBusy = true;
  emit();
  try {
    if (effectiveMode === 'auto' && !body.plan_only && !forceAuto && S.ui.autoAck !== text) {
      let mc = S.ui.modeCheck;
      if (!mc || mc.text !== text) {
        try {
          const mj = await PDC.api('/api/mode-check', { text: text, mode: 'auto' });
          mc = { text: text, mismatch: !!mj.mismatch, reason: mj.reason || '' };
          S.ui.modeCheck = mc;
        } catch (e) { mc = null; }
      }
      if (mc && mc.mismatch) {
        S.ui.modeConfirm = { text: text, reason: mc.reason };
        emit();
        return;
      }
      if (forceAuto) body.force_auto = true;
    } else if (effectiveMode === 'auto' && forceAuto) {
      body.force_auto = true;
    }

    const textPreview = composeTextPreview(text, wireAttachments);
    if (textPreview.totalChars > MAX_COMPOSE_TEXT_CHARS) {
      const proceed = await askTruncatedInputDecision(textPreview);
      if (!proceed) return;
      body.acknowledge_truncation = true;
      body.allow_truncate = true;
    }

    const pre = await securityPreflight(body);
    if (!pre || !pre.send) return;
    if (pre.choice === 'ack') body.acknowledge_secrets = true;
    else if (pre.choice === 'redact') body.redact_secrets = true;

    const viaChat = !!text && effectiveMode !== 'new' && !(effectiveMode === 'auto' && forceAuto);
    if (viaChat) {
      body.prompt = text;
      body.mode = forceAskInScratchpad ? 'ask' : MODES[effectiveMode].api;
    }
    pendingSubmit = {
      key: idempotencyKey,
      scope: capturedScopeKey,
      rev: capturedRev,
      baseSig: baseSig,
    };
    let r = null;
    try {
      r = (effectiveMode === 'auto' && forceAuto)
        ? await PDC.api('/api/auto', body).then((res) => {
            if (!res.ok) PDC.toast(res.detail || 'could not start', true);
            refreshState();
            return res;
          })
        : await startRun(body, viaChat ? '/api/chat' : '/api/run');
    } catch (e) {
      PDC.toast(PDC.t('errors.connection_failed', null, 'Could not reach the server.'), true);
      refreshState();
      r = null;
    }
    if (r && r.ok) {
      if (pendingSubmit && pendingSubmit.key === idempotencyKey) pendingSubmit = null;
      if (effectiveMode === 'new' && body.build !== 'preview') {
        const el = document.getElementById('path');
        if (el && document.activeElement !== el) el.value = body.project;
        S.opts.new = S.opts.new || {};
        S.opts.new.complex = false;
        saveOpts();
        refreshState();
      }
      clearScopedDraft(capturedScope);
      if (RT.sessionEpoch === capturedEpoch) {
        if (RT.composerRev === capturedRev) {
          S.drafts[effectiveMode] = '';
          if (inputEl) inputEl.value = '';
          if (!storageDenied && !((S.status || {}).root) && S.activeSessionId === GUI_DEFAULT_SESSION) {
            try { localStorage.removeItem(DRAFT_KEY); } catch (e) { markStorageDenied(); }
          }
          S.attachments = [];
          S.pinned = [];
        }
        stick.current = true;
        emit();
      }
    }
  } finally {
    sendInFlight = null;
    S.ui.preflightBusy = false;
    emit();
  }
}

// ---- review (staged diff) ----
function openPreviewTab() {
  if (S.ws.page) window.open('/preview/' + String(S.ws.page).split('/').map(encodeURIComponent).join('/') + '?v=' + S.ws.previewRev, '_blank', 'noopener,noreferrer');
}

PDC.startRun = startRun;
PDC.openWsTab = (t) => setWsTab(t);
PDC.enterTaskMode = () => {
  S.mode = 'task';
  lsSet('pedacito_mode', 'task');
  emit();
};
PDC.applyPlanPayload = applyPlanPayload;
PDC.loadPromptReport = loadPromptReport;
PDC.runPlan = function () {
  const info = S.plan || {};
  if (!info.exists) { PDC.toast('There is no plan to run yet.', true); return; }
  PDC.api('/api/plan/execute', {}).then((j) => {
    if (!j.ok) {
      PDC.toast(j.detail || PDC.t('gui.plan.execute_error', null, 'Could not execute the plan.'), true);
      return;
    }
    PDC.toast(PDC.t('gui.plan.execute_started', null, 'Executing reviewed plan.'));
    refreshState();
  });
};

// ---- menu actions ----
function checkModel() {
  PDC.api('/api/check_model', {}).then((j) => {
    if (j && j.ok === false) PDC.toast(j.detail || 'Could not check model.', true);
    else PDC.toast(PDC.t('gui.check_model.started', null, 'Checking model readiness\u2026'));
    refreshState();
  });
}

PDC.popout = (view, title) => {
  const v = String(view || '').trim().toLowerCase();
  if (!v) return;
  const label = title || ('Pedacito \u00b7 ' + v);
  if (window.DesktopBridge && typeof window.DesktopBridge.popout_window === 'function') {
    try {
      window.DesktopBridge.popout_window(v, label);
      return;
    } catch (e) {}
  }
  window.open('/?view=' + encodeURIComponent(v) + '&popout=1', '_blank', 'noopener');
};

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

function calibrateAllProfiles() {
  if (PDC.calibrateAll) { PDC.calibrateAll(); return; }
  settingsPromise.then(() => { if (PDC.calibrateAll) PDC.calibrateAll(); });
}

PDC.openBenchmarks = openBenchmarks;
PDC.openArena = openArena;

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

let lastServerTheme = null;
let lastServerHighContrast = null;
function applyTheme(t, userPick) {
  if (!t) return;
  clearThemeTokens();
  if (t === 'slate') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', t);
  document.documentElement.dataset.themeName = t;
  lsSet('pedacito_theme', t);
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

function applyThemePayload(payload, explicitEngine) {
  if (!payload || !payload.themes) return;
  paintThemePayload(payload, explicitEngine);
  applyHighContrast(payload);
}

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
  const marker = lsGet('pedacito_theme', '') || '';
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
      lsSet('pedacito_theme', attr);
      return;
    }
  }
  if (isCssScheme(active)) {
    const css = (!explicitEngine && isCssScheme(payload.gui_theme)) ? payload.gui_theme : active;
    clearThemeTokens();
    if (css === 'slate') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', css);
    document.documentElement.dataset.themeName = css;
    lsSet('pedacito_theme', css);
  } else {
    applyThemeTokens(tokens, active);
    document.documentElement.removeAttribute('data-theme');
    document.documentElement.dataset.themeName = active;
    lsSet('pedacito_theme', active);
  }
}

function loadActiveTheme() {
  return PDC.api('/api/themes').then((j) => {
    if (j && j.ok) applyThemePayload(j);
    return j;
  }).catch(() => null);
}

function setHighContrast(on) {
  return PDC.api('/api/themes/high-contrast', { on: !!on }).then((j) => {
    if (j && j.ok) {
      applyThemePayload(j);
      lsSet('pedacito_settings_sync', String(Date.now()));
      if (PDC.refreshState) PDC.refreshState();
    }
    return j;
  }).catch(() => null);
}
PDC.setHighContrast = setHighContrast;

function openThemeManager() { openThemeManagerModal(showThemeManager); }

function showThemeManager(initial) {
  const marker0 = lsGet('pedacito_theme', '') || '';
  const attr0 = document.documentElement.getAttribute('data-theme') || '';
  const st = {
    themes: initial.themes || {},
    builtin: new Set(initial.builtin_names || []),
    active: initial.active_theme,
    project: initial.project_theme || null,
    draft: { ...(initial.themes[initial.active_theme] || {}) },
    cssSchemes: initial.css_schemes || [],
    mode: isCssScheme(marker0) ? 'css'
      : (marker0 ? 'engine'
        : (isCssScheme(attr0) ? 'css'
          : (isCssScheme(initial.active_theme) ? 'css' : 'engine'))),
    cssActive: '',
    selected: initial.active_theme,
  };
  st.cssActive = st.mode === 'css'
    ? (isCssScheme(initial.gui_theme) ? initial.gui_theme
      : (marker0 || attr0 || initial.active_theme || 'slate')) : '';

  let ui = null;
  function renderGrid(gridEl) {
    const grid = gridEl || (ui && ui.grid);
    if (!grid) return;
    clear(grid);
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
    applyTheme(name, true);
    st.mode = 'css';
    st.cssActive = name;
    renderGrid();
    ui.say('Active: ' + ((CSS_SCHEME_META[name] || {}).label || name), 'ok');
    if (document.documentElement.getAttribute('data-high-contrast') === 'true') {
      loadActiveTheme();
    }
  }

  function selectTheme(name) {
    ui.say('Switching to ' + name + '\u2026');
    PDC.api('/api/themes/select', { name }).then((j) => {
      if (!j || !j.ok) { ui.say((j && j.detail) || 'Could not switch theme.', 'err'); return; }
      st.themes = j.themes || st.themes;
      st.builtin = new Set(j.builtin_names || []);
      st.active = j.active_theme;
      st.project = j.project_theme || null;
      st.selected = st.active;
      st.draft = { ...(st.themes[st.selected] || {}) };
      ui.nameInp.value = st.builtin.has(st.selected) ? '' : st.selected;
      ui.syncInputs(st.draft);
      applyThemePayload(j, true);
      if (isCssScheme(st.active)) {
        lastServerTheme = j.gui_theme || st.active;
        st.mode = 'css';
        st.cssActive = st.active;
      } else {
        st.mode = 'engine';
      }
      renderGrid();
      ui.delBtn.disabled = st.builtin.has(st.selected);
      ui.say('Active: ' + st.selected + (st.project ? ' (project override)' : ''), 'ok');
    }).catch(() => ui.say('Could not switch theme.', 'err'));
  }

  ui = buildThemeManagerUI(initial, st, {
    renderGrid,
    applyThemePayload,
    setHighContrast,
    loadActiveTheme,
    hcLabel: PDC.t('gui.theme.high_contrast', null, 'High contrast (WCAG AAA)'),
  });
  const activeName = st.mode === 'css' && st.cssActive ? st.cssActive : st.active;
  if (st.project) ui.say('Active: ' + activeName + ' (project override)', 'ok');
  else ui.say('Active: ' + activeName, 'ok');
}
PDC.openThemes = openThemeManager;

function clearTerm() { PDC.api('/api/term_clear', {}); }

// Deterministic symbol rename
function renameSymbolDialog() {
  // /api/refactor/rename
  return openRenameSymbolDialog();
}

// ------------------------------------------------------------------ image generation dialog ---
function imageGenDialog() {
  const s = S.status || {};
  const noProfileLabel = PDC.t('gui.image.no_profile', null, '(no image profile configured)');
  const es = PDC.lang === 'es';

  const promptEl = h('textarea', {
    id: 'imgGenPrompt', rows: '3',
    placeholder: PDC.t('gui.image.prompt_ph', null, 'Describe the image to generate\u2026'),
  });
  const negEl = h('input', {
    id: 'imgGenNeg', type: 'text',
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
    if (!tileChk.checked) { tileChk.checked = true; paintPreview(); }
    const current = (promptEl.value || '').trim();
    if (current.toLowerCase().indexOf('seamless tileable') >= 0
        || current.toLowerCase().indexOf(seamlessGuidance.toLowerCase()) >= 0) return;
    promptEl.value = (current ? current.replace(/[.,\s]+$/, '') + '. ' : '')
      + seamlessGuidance;
  });
  const profSel = h('select', { id: 'imgGenProfile' });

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
    id: 'imgGenOut', type: 'text', class: 'mono', spellcheck: false,
    placeholder: PDC.t('gui.image.out_ph', null, 'Optional save path (e.g. assets/hero.png)'),
  });
  const tileChk = h('input', { id: 'imgGenTilePreview', type: 'checkbox' });
  const tileGrid = h('div', { class: 'img-gen-tile-grid', id: 'imgGenTileGrid', hidden: true });
  const tileImgs = [];
  for (let i = 0; i < 4; i += 1) {
    const tile = h('img', { alt: PDC.t('gui.image.tile_preview_alt', null, '2x2 tiled texture preview') });
    tileImgs.push(tile);
    tileGrid.appendChild(tile);
  }
  const tileToggle = h('label', {
    class: 'img-gen-toggle',
    title: PDC.t('gui.image.tile_preview_title', null,
      'Repeat the image 2x2 to check whether opposite edges meet without a seam'),
  }, tileChk, h('span', { text: PDC.t('gui.image.tile_preview', null, '2x2 tile preview') }));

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
    type: 'button', class: 'small',
    text: PDC.t('gui.image.copy_path', null, 'Copy path'),
    onclick: () => {
      if (!lastRelPath) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(lastRelPath).then(
          () => PDC.toast(PDC.t('gui.image.path_copied', { path: lastRelPath }, 'Copied: ' + lastRelPath)),
          () => PDC.toast(lastRelPath)
        );
      } else PDC.toast(lastRelPath);
    },
  });
  metaRow.appendChild(metaText);
  metaRow.appendChild(copyBtn);
  previewWrap.appendChild(previewImg);
  previewWrap.appendChild(tileGrid);
  previewWrap.appendChild(metaRow);

  const field = (label, el) => h('label', { class: 'img-gen-field' },
    h('span', { class: 'muted small-text', text: label }), el);

  const setupNoteText = h('span', {
    text: PDC.t('gui.image.setup_hint', null, 'No image profile detected yet. Scan a local image server (e.g. Lemonade sd-cpp) or add a profile with modality = "image" in Settings.'),
  });
  const setupNote = h('div', { class: 'note-box row', style: 'align-items:center;gap:8px;flex-wrap:wrap' },
    setupNoteText,
    h('button', {
      type: 'button', class: 'small',
      text: PDC.t('gui.image.open_settings', null, 'Open Settings'),
      onclick: () => { if (typeof callSettings === 'function') callSettings(); },
    }));

  let modalClosed = false;
  let busy = false;
  let controller = null;
  let cancelId = '';
  let timer = null;
  let startedAt = 0;
  let runSeq = 0;
  let cancelledRequested = false;
  let genBtn = null;
  let cancelBtn = null;

  const collectImageProfiles = (st) => {
    const src = st || {};
    const calMap = src.calibration || {};
    const catMap = (src.profile_catalog && typeof src.profile_catalog === 'object' && !Array.isArray(src.profile_catalog))
      ? src.profile_catalog : {};
    const details = Array.isArray(src.profile_details) ? src.profile_details : [];
    const models = Object.assign({}, src.profile_models || {});
    const names = [];
    const add = (n) => { if (n && names.indexOf(n) < 0) names.push(n); };
    Object.keys(calMap).forEach((n) => {
      if (calMap[n] && calMap[n].is_image_model) add(n);
    });
    Object.keys(catMap).forEach((n) => {
      if (catMap[n] && catMap[n].is_image_model) add(n);
      if (catMap[n] && catMap[n].model && !models[n]) models[n] = catMap[n].model;
    });
    details.forEach((d) => {
      if (d && d.is_image_model) add(d.name);
      if (d && d.name && d.model && !models[d.name]) models[d.name] = d.model;
    });
    const activeProf = src.profile || src.default_profile || '';
    return { names, models, activeProf };
  };

  const paintProfiles = (st) => {
    const info = collectImageProfiles(st);
    const prev = profSel.value || '';
    clear(profSel);
    if (!info.names.length) {
      profSel.appendChild(h('option', { value: '', text: noProfileLabel }));
      profSel.disabled = true;
      setupNote.hidden = false;
      return;
    }
    profSel.disabled = false;
    info.names.forEach((n) => {
      const m = info.models[n] ? ' \u00B7 ' + info.models[n] : '';
      profSel.appendChild(h('option', { value: n, text: n + m }));
    });
    const wanted = info.names.indexOf(prev) >= 0 ? prev
      : (info.names.indexOf(info.activeProf) >= 0 ? info.activeProf : info.names[0]);
    profSel.value = wanted;
    setupNote.hidden = true;
  };
  paintProfiles(s);

  const elapsedLabel = (sec) => PDC.t(
    'gui.image.generating_elapsed', { seconds: sec },
    es ? ('Cargando modelo / generando (' + sec + 's)\u2026')
       : ('Loading model / generating (' + sec + 's)\u2026'));

  const setButtonsBusy = (isBusy) => {
    if (genBtn) genBtn.disabled = !!isBusy;
    if (cancelBtn) cancelBtn.disabled = !isBusy;
  };
  const stopTimer = () => { if (timer) { clearInterval(timer); timer = null; } };
  const tickElapsed = () => {
    if (!busy) return;
    const sec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
    statusEl.textContent = elapsedLabel(sec);
  };

  const postImage = (path, payload, signal) => {
    const headers = { 'Content-Type': 'application/json' };
    if (S.activeSessionId && S.activeSessionId !== GUI_DEFAULT_SESSION) {
      headers['X-Pedacito-Session'] = S.activeSessionId;
    }
    if (PDC.remote && PDC.remote.token) {
      headers['Authorization'] = 'Bearer ' + PDC.remote.token;
      if (PDC.remote.csrf) headers['X-Pedacito-CSRF'] = PDC.remote.csrf;
    }
    return fetch(path, {
      method: 'POST', headers, body: JSON.stringify(payload || {}), signal,
    }).then((r) => r.json().then(
      (j) => { j._status = r.status; return j; },
      () => ({ ok: false, detail: 'bad response', _status: r.status })));
  };

  const cancelActive = (quiet) => {
    if (!busy && !controller) { cancelId = ''; stopTimer(); return; }
    cancelledRequested = true;
    runSeq += 1;
    stopTimer();
    const id = cancelId;
    cancelId = '';
    if (id) {
      try {
        PDC.api('/api/image/cancel', { cancel_id: id }).catch(() => {});
      } catch (e) { /* best-effort cancel signal */ }
    }
    if (controller) {
      const ctrl = controller;
      controller = null;
      try { ctrl.abort(); } catch (e) { /* already settled */ }
    }
    busy = false;
    setButtonsBusy(false);
    if (!quiet) {
      statusEl.textContent = PDC.t('gui.image.cancelled', null,
        es ? 'Generaci\u00f3n cancelada.' : 'Generation cancelled.');
      statusEl.className = 'img-gen-status muted small-text';
    }
  };

  const body = h('div', { class: 'img-gen-dialog' },
    setupNote,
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

  const doGenerate = () => {
    if (busy) return false;
    const prompt = (promptEl.value || '').trim();
    if (!prompt) {
      PDC.toast(PDC.t('gui.image.prompt_required', null, 'Enter a prompt first.'), true);
      promptEl.focus();
      return false;
    }
    const payload = { prompt: prompt, size: sizeSel.value || '1024x1024' };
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

    const seq = ++runSeq;
    cancelledRequested = false;
    busy = true;
    cancelId = 'img-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
    payload.cancel_id = cancelId;
    const ctrl = new AbortController();
    controller = ctrl;
    setButtonsBusy(true);
    startedAt = Date.now();
    statusEl.textContent = elapsedLabel(0);
    statusEl.className = 'img-gen-status muted small-text';
    stopTimer();
    timer = setInterval(tickElapsed, 1000);

    const cleanup = () => {
      if (seq !== runSeq) return false;
      busy = false;
      controller = null;
      cancelId = '';
      stopTimer();
      setButtonsBusy(false);
      return true;
    };

    postImage('/api/image/generate', payload, ctrl.signal).then((j) => {
      if (seq !== runSeq) return;
      if (!cleanup()) return;
      if (cancelledRequested) return;
      if (!j || j.ok === false) {
        statusEl.textContent = (j && j.detail) || PDC.t('gui.image.failed', null, 'Image generation failed.');
        statusEl.className = 'img-gen-status err small-text';
        return;
      }
      lastRelPath = j.rel_path || j.path || '';
      const dims = (j.width && j.height) ? (j.width + '\u00d7' + j.height) : '';
      const lat = j.elapsed_s != null ? (Number(j.elapsed_s).toFixed(2) + 's') : '';
      const bits = [lastRelPath, dims, lat, j.model || ''].filter(Boolean);
      metaText.textContent = bits.join(' \u00b7 ');
      const bust = (j.url.indexOf('?') >= 0 ? '&' : '?') + '_t=' + Date.now();
      lastImageSrc = j.url + bust;
      previewImg.src = lastImageSrc;
      paintPreview();
      previewWrap.hidden = false;
      let doneText = PDC.t('gui.image.done', { path: lastRelPath }, 'Saved to ' + lastRelPath);
      if (j.vram_handoff) doneText += ' \u00b7 ' + j.vram_handoff;
      statusEl.textContent = doneText;
      statusEl.className = 'img-gen-status ok small-text';
      refreshState();
    }).catch((err) => {
      if (seq !== runSeq) return;
      if (!cleanup()) return;
      if (cancelledRequested || (err && err.name === 'AbortError')) {
        statusEl.textContent = PDC.t('gui.image.cancelled', null,
          es ? 'Generaci\u00f3n cancelada.' : 'Generation cancelled.');
        statusEl.className = 'img-gen-status muted small-text';
        return;
      }
      statusEl.textContent = PDC.t('errors.connection_failed', null, 'Could not reach the server.');
      statusEl.className = 'img-gen-status err small-text';
    });
    return false;
  };

  const closeLabel = PDC.t('common.close', null, 'Close');
  const cancelLabel = PDC.t('common.cancel', null, 'Cancel');
  const openSettingsLabel = PDC.t('gui.image.open_settings', null, 'Open Settings');
  const modal = PDC.modal(
    PDC.t('gui.image.dialog_title', null, '\uD83C\uDFA8 Generate Image'),
    body,
    [
      { label: closeLabel, noPersona: true },
      { label: openSettingsLabel, noPersona: true,
        onclick: (close) => {
          cancelActive(true);
          close();
          setTimeout(() => callSettings({ tab: 'profiles' }), 0);
          return false;
        } },
      { label: cancelLabel, noPersona: true,
        onclick: () => { cancelActive(false); return false; } },
      { label: PDC.t('gui.image.generate_btn', null, 'Generate'), primary: true,
        noPersona: true, stay: true, onclick: doGenerate },
    ],
    { wide: true, onClose: () => { modalClosed = true; cancelActive(true); } },
  );
  const footBtns = (modal && modal.box)
    ? Array.from(modal.box.querySelectorAll('.modal-foot button')) : [];
  genBtn = (modal && modal.box)
    ? modal.box.querySelector('.modal-foot button.primary') : null;
  footBtns.forEach((b) => {
    if ((b.textContent || '').trim() === cancelLabel) cancelBtn = b;
  });
  setButtonsBusy(false);

  // Refresh profiles asynchronously: the project may still be opening or the
  // config may have changed since the last /api/state poll.
  const refreshProfiles = () => {
    if (modalClosed) return;
    if (typeof refreshState !== 'function') return;
    Promise.resolve(refreshState({ full: true })).then(() => {
      if (modalClosed) return;
      paintProfiles(S.status || {});
      if (!profSel.disabled && profSel.options && profSel.options.length) return;
      return PDC.api('/api/settings').then((sj) => {
        if (modalClosed || !sj || sj.ok === false) return;
        const cur = S.status || {};
        paintProfiles({
          calibration: sj.calibration || cur.calibration || {},
          profile_models: cur.profile_models || {},
          profile_catalog: cur.profile_catalog || {},
          profile: sj.active_profile || cur.profile || '',
          default_profile: cur.default_profile || '',
        });
      }).catch(() => {});
    }).catch(() => {});
  };
  setTimeout(refreshProfiles, 0);
  setTimeout(() => { promptEl.focus(); }, 30);
  return modal;
}
// ------------------------------------------------------------------ project dialogs ---
function _needRoot() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return false; }
  return true;
}

function memoryDialog() { return openMemoryDialog(); }

function skillsDialog() {
  const body = h('div', {});
  const list = h('div', {});
  const detail = h('div', {});
  const editor = h('div', {});
  const note = h('div', { class: 'muted small-text' });
  const pinBox = h('div', {});
  let rows = [], matchNames = [];
  const filter = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'filter by name or description\u2026', oninput: () => paintList(),
  });
  const task = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'type a task to preview which skills match (Enter)',
    onkeydown: (e) => { if (e.key === 'Enter') previewMatches(); },
  });
  const newBtn = h('button', { class: 'primary', text: '+ New Custom Skill', onclick: () => openEditor(null) });

  function skillRef(name) { return 'skill:' + name; }
  function isSkillPinned(name) { return S.pinned.some((p) => p.insert === skillRef(name)); }
  function pinSkill(r) {
    if (!isSkillPinned(r.name)) {
      S.pinned.push({
        kind: 'skill', label: r.name, insert: skillRef(r.name), skillName: r.name,
        detail: (r.scope || 'skill') + ' skill: ' + (r.description || ''),
      });
    }
    emit(); paintPins(); paintList();
    PDC.toast('Skill \u201c' + r.name + '\u201d will be injected into the next task.');
  }
  function unpinSkill(name) {
    S.pinned = S.pinned.filter((p) => p.insert !== skillRef(name));
    emit(); paintPins(); paintList();
    PDC.toast('Removed \u201c' + name + '\u201d from the next task.');
  }
  function paintPins() {
    PDC.clear(pinBox);
    const pins = S.pinned.filter((p) => String(p.insert || '').indexOf('skill:') === 0);
    if (!pins.length) return;
    const box = h('div', { class: 'note-box', style: 'margin:6px 0' },
      h('div', { class: 'row' },
        h('b', { text: 'Pinned for the next task' }),
        h('span', { class: 'grow muted small-text', text: 'full checklist body, injected through the pinned-context block' }),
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
        h('span', { class: 'grow muted', text: (row.description || '') + (chars ? ' \u00b7 ' + chars + ' chars' : '') }),
        h('button', { class: 'ghost small danger', text: 'Remove', onclick: () => unpinSkill(name) })));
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
        ? 'This task injects: ' + matchNames.join(', ') + ' (top 2 matches, \u22641,200 chars of checklist).'
        : 'No skill triggers match this task.';
      paintList();
    });
  }
  function paintList() {
    PDC.clear(list);
    const needle = (filter.value || '').trim().toLowerCase();
    const shown = rows.filter((r) => !needle || r.name.indexOf(needle) >= 0 || (r.description || '').toLowerCase().indexOf(needle) >= 0);
    if (!shown.length) { list.appendChild(h('div', { class: 'tip', text: 'No skills match the filter.' })); return; }
    shown.forEach((r) => {
      const matched = matchNames.indexOf(r.name) >= 0;
      const custom = r.scope !== 'bundled';
      const pinned = isSkillPinned(r.name);
      list.appendChild(h('div', { class: 'row small-text', style: 'padding:3px 0;cursor:pointer', onclick: () => showDetail(r) },
        h('span', { class: 'tag' + (matched ? ' act' : ''), text: r.scope }),
        h('b', { text: r.name, style: 'min-width:200px' }),
        matched ? h('span', { class: 'tag act', text: 'matches task' }) : null,
        h('span', { class: 'grow muted', text: r.description }),
        h('button', { class: pinned ? 'ghost small' : 'primary small', text: pinned ? 'Pinned for next task' : 'Use in next task',
          onclick: (e) => { e.stopPropagation(); if (pinned) unpinSkill(r.name); else pinSkill(r); } }),
        custom ? h('button', { class: 'ghost small', text: 'Edit', onclick: (e) => { e.stopPropagation(); openEditor(r); } }) : null,
        custom ? h('button', { class: 'ghost small danger', text: 'Delete', onclick: (e) => {
          e.stopPropagation();
          PDC.confirm('Delete the ' + r.scope + ' skill \u201c' + r.name + '\u201d?', 'Delete', true).then((ok) => {
            if (!ok) return;
            PDC.api('/api/skills/delete', { name: r.name, scope: r.scope }).then((j) => {
              if (!j.ok) { PDC.toast(j.detail || 'could not delete', true); return; }
              PDC.toast('Skill deleted.'); rows = j.skills || []; paintList(); PDC.clear(detail);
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
        h('b', { text: r.name }), h('span', { class: 'tag', text: r.scope }),
        h('span', { class: 'muted small-text grow', text: r.source || '' }),
        h('button', { class: pinned ? 'ghost small' : 'primary small', text: pinned ? 'Pinned for next task' : 'Use in next task',
          onclick: () => { if (pinned) unpinSkill(r.name); else pinSkill(r); } })),
      h('div', { class: 'small-text', style: 'margin:4px 0', text: 'triggers: ' + ((r.triggers || []).join(', ') || '(none)') }),
      h('pre', { class: 'diffwrap', style: 'max-height:26vh;overflow:auto;margin:0;white-space:pre-wrap', text: r.body || '' })));
  }

  const nameInp = h('input', { type: 'text', class: 'grow', spellcheck: false, placeholder: 'slug, e.g. alpine-dark-mode' });
  const descInp = h('input', { type: 'text', class: 'grow', placeholder: 'one line: when to use this skill (also the draft prompt)' });
  const trigInp = h('input', { type: 'text', class: 'grow', spellcheck: false, placeholder: 'comma-separated keywords, e.g. alpine, dark mode, toggle' });
  const bodyInp = h('textarea', { rows: 7, spellcheck: false, style: 'width:100%', placeholder: 'the numbered checklist the model follows (prompt text, never executed)' });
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
    }, () => { draftBtn.disabled = false; draftBtn.textContent = '\u2726 Auto-Draft from Description'; PDC.toast('The GUI server did not answer.', true); });
  } });
  function save(scope) {
    const payload = { name: nameInp.value.trim(), description: descInp.value.trim(), triggers: trigInp.value, body: bodyInp.value, scope: scope };
    if (!payload.name) { PDC.toast('Give the skill a slug name.', true); return; }
    PDC.api('/api/skills', payload).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not save', true); return; }
      PDC.toast('Saved \u201c' + payload.name + '\u201d to the ' + scope + ' library.');
      rows = j.skills || []; paintList(); PDC.clear(editor);
    });
  }
  function openEditor(r) {
    PDC.clear(editor);
    nameInp.value = r ? r.name : ''; descInp.value = r ? r.description : '';
    trigInp.value = r ? (r.triggers || []).join(', ') : ''; bodyInp.value = r ? r.body : '';
    editor.appendChild(h('div', { class: 'note-box', style: 'margin-top:10px' },
      h('b', { text: r ? 'Edit skill: ' + r.name : 'New custom skill' }),
      h('div', { class: 'form', style: 'margin-top:6px' },
        h('label', { text: 'Name (slug)' }), nameInp,
        h('label', { text: 'Description' }), descInp,
        h('label', { text: 'Triggers' }), trigInp,
        h('label', { text: 'Checklist body' }), bodyInp),
      h('div', { class: 'row', style: 'margin-top:8px' },
        draftBtn, h('span', { class: 'grow' }),
        h('button', { text: 'Cancel', onclick: () => PDC.clear(editor) }),
        h('button', { class: 'primary', text: 'Save to Project', title: S.status.root ? '' : 'No project open: saves into the scratchpad project', onclick: () => save('project') }),
        h('button', { class: 'primary', text: 'Save to Global', onclick: () => save('user') }))));
    nameInp.focus();
  }

  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, filter, newBtn));
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, task, h('button', { text: 'Preview matches', onclick: previewMatches })));
  body.appendChild(note); body.appendChild(pinBox); body.appendChild(list); body.appendChild(detail); body.appendChild(editor);
  paintPins();
  PDC.modal('Skills library & creator', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/skills').then((j) => {
    if (!j.ok) { note.textContent = j.detail || 'Could not load the skills library.'; return; }
    rows = j.skills || []; paintList(); paintPins();
  }, () => { note.textContent = 'The GUI server did not answer.'; });
}
PDC.skillsDialog = skillsDialog;
PDC.consolidateSession = consolidateSession;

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

// On-demand project checks
function pruneDialog() { return openPruneDialog(); }
function resetDialog() { return openResetDialog(); }

// =============================================================== components ===
function ProfileSelect(props) {
  const s = S.status;
  const peek = props.peek;
  const profiles = peek ? peek.profiles : (s.profiles || []);
  const defName = peek ? peek.default : s.default_profile;
  const active = S.ui.pendingProfile !== null ? S.ui.pendingProfile
    : (s.profile && s.profile !== defName ? s.profile : '');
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
      label: label + ' \u00B7 \u26A0 server offline', disabled: false,
      title: 'the model server is not reachable \u2014 you can still select it and start the server anytime' };
    return { label: label, disabled: false, title: '' };
  };
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const tabChanged = el.dataset.session !== S.activeSessionId;
    if (tabChanged || (el.value !== active && document.activeElement !== el)) {
      el.value = active;
      el.dataset.session = S.activeSessionId;
    }
  }, [active, profiles.join(','), S.activeSessionId]);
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

function ThinkingSelect(props) {
  const s = S.status || {};
  const spec = s.thinking_spec || {};
  const mode = spec.mode || 'none';
  const options = Array.isArray(spec.options) ? spec.options : [];
  const disabled = mode === 'none' || !options.length;
  const rawCur = String(s.thinking_effective || s.thinking_level || 'default').toLowerCase();
  const current = disabled ? 'none' : (options.indexOf(rawCur) >= 0 ? rawCur : 'default');
  const maxLvl = String(s.max_thinking_level || 'high').toLowerCase();
  const THINKING_RANK = { off: 0, on: 1, low: 1, medium: 2, high: 3, xhigh: 4 };
  const uiHint = String(spec.ui_hint || '').trim();
  const baseTitle = disabled
    ? PDC.t('gui.thinking.na_title', null, 'Thinking controls are not available for this model (mode: none).')
    : PDC.t('gui.thinking.title', { max: thinkingLevelLabel(maxLvl) },
        'Session thinking level (applies to this tab without modifying your saved profile). Max ceiling: ' + thinkingLevelLabel(maxLvl) + '.');
  const title = uiHint ? (baseTitle + '\n' + uiHint) : baseTitle;
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const tabChanged = el.dataset.session !== S.activeSessionId;
    if (tabChanged || (el.value !== current && document.activeElement !== el)) {
      el.value = current;
      el.dataset.session = S.activeSessionId;
    }
  }, [current, options.join(','), mode, S.activeSessionId]);
  return html`
    <label class=${'chip thinking-control' + (disabled ? ' disabled' : '')}
           id="topbarThinkingControl" title=${title}>
      <span class="muted small-text">${PDC.t('gui.thinking.short', null, 'Think')}</span>
      <select id="topbarThinkingSelect" ref=${ref}
              aria-label=${PDC.t('gui.thinking.label', null, 'Thinking')}
              title=${title}
              value=${current}
              disabled=${disabled || !!props.busy}
              onchange=${(e) => { if (!disabled) setThinkingLevel(e.target.value); }}>
        ${disabled
          ? html`<option value="none">${PDC.t('gui.thinking.na', null, 'N/A')}</option>`
          : options.map((lvl) => {
              const clamped = THINKING_RANK[lvl] !== undefined
                && THINKING_RANK[maxLvl] !== undefined
                && THINKING_RANK[lvl] > THINKING_RANK[maxLvl];
              const optLabel = clamped
                ? PDC.t('gui.thinking.clamped_option',
                    { level: thinkingLevelLabel(lvl), max: thinkingLevelLabel(maxLvl) },
                    thinkingLevelLabel(lvl) + ' (\u2192 ' + thinkingLevelLabel(maxLvl) + ')')
                : thinkingLevelLabel(lvl);
              const optTitle = clamped
                ? PDC.t('gui.thinking.clamped_option_title',
                    { level: thinkingLevelLabel(lvl), max: thinkingLevelLabel(maxLvl) },
                    'Clamped to max_thinking_level: ' + thinkingLevelLabel(maxLvl))
                : undefined;
              return html`<option key=${lvl} value=${lvl} title=${optTitle}>${optLabel}</option>`;
            })}
      </select>
    </label>`;
}

function TopBar() {
  const s = S.status, j = job();
  const pathRef = useRef(null);
  useEffect(() => {
    const el = pathRef.current;
    if (el && s.root && document.activeElement !== el && el.value !== s.root) el.value = s.root;
  }, [s.root]);
  const peekOn = S.peek && pathRef.current && pathRef.current.value.trim() &&
    pathRef.current.value.trim() !== s.root && !j;
  const indexed = s.indexed || s.has_index;
  const idxTitle = indexed
    ? (s.index_time ? 'indexed ' + new Date(s.index_time * 1000).toLocaleString()
                    : 'index present') + ' \u2014 Click for quick index (no model calls). Shift-click for AI summaries (model calls).'
    : 'no index yet \u2014 Click for quick index (no model calls). Shift-click for AI summaries (model calls).';
  const open = () => openProject((pathRef.current && pathRef.current.value || '').trim(), S.ui.pendingProfile || '');
  const activeProf = s.profile || s.default_profile || '';
  const profOffline = ((S.profile_availability || {})[activeProf] === 'offline');
  const lw = s.lease_wait || null;
  const sessionProfiles = s.profiles || [];
  const activeCal = (s.calibration || {})[activeProf] || {};
  const activeHosted = !!activeCal.is_hosted;
  const activeImage = !!activeCal.is_image_model;
  const eng = s.engine || {};
  const teleVisible = Boolean((s.root && s.telemetry && s.telemetry.context_tokens) || s.job || (s.llm_call && s.llm_call.started));
  const rawPhase = eng.phase || (j ? 'gather' : 'idle');
  const termStatus = (!j && (rawPhase === 'done' || s.terminal_status || RT.lastEndedJob))
    ? resolveTerminalStatus(s, null)
    : '';
  const phase = (termStatus && termStatus !== 'done') ? termStatus : rawPhase;
  const phaseName = {
    idle: PDC.t('gui.phase.idle', null, 'Idle'),
    gather: PDC.t('gui.phase.gather', null, 'Gathering'),
    edit: PDC.t('gui.phase.edit', null, 'Editing'),
    verify: PDC.t('gui.phase.verify', null, 'Verifying'),
    repair: PDC.t('gui.phase.repair', null, 'Repairing'),
    done: PDC.t('gui.phase.done', null, 'Done'),
    failed: PDC.t('gui.phase.failed', null, PDC.lang === 'es' ? 'Fallido' : 'Failed'),
    cancelled: PDC.t('gui.phase.cancelled', null, PDC.lang === 'es' ? 'Detenido' : 'Stopped'),
    partial: PDC.t('gui.phase.partial', null, PDC.lang === 'es' ? 'Parcial' : 'Partial'),
    blocked: PDC.t('gui.phase.blocked', null, PDC.lang === 'es' ? 'Bloqueado' : 'Blocked'),
  }[phase] || PDC.t('gui.phase.idle', null, 'Idle');
  return html`
    <header id="topbar" data-tb-expanded=${S.ui.mobileTopbarExpanded ? '1' : '0'}>
      <div class="tb-row" id="tbRow1">
        <div class="brand"><img class="brand-icon" src="/static/icons/pedacito.svg" alt="" width="20" height="20" /><span class="brand-word">pe<span>da</span>cito</span></div>
        <button id="mobileTopbarToggle" type="button" class="ghost small"
                aria-expanded=${S.ui.mobileTopbarExpanded ? 'true' : 'false'}
                title=${PDC.t('gui.topbar.toggle', null, 'Show/hide toolbar controls')}
                onClick=${() => { S.ui.mobileTopbarExpanded = !S.ui.mobileTopbarExpanded; emit(); }}>
          ${S.ui.mobileTopbarExpanded ? '\u25B4' : '\u25BE'}
        </button>
        <div id="projectBar">
          <input type="text" id="path" ref=${pathRef} placeholder=${PDC.t('gui.project.path_ph', null, '/path/to/your/project')}
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => { S.peek = null; RT.peeked = ''; peek(e.target.value.trim()); }}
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
            <${MenuItem} label=${PDC.t('gui.menu.quick_index', null, 'Quick index (no summaries)')} disabled=${!!j || !s.root} action=${() => buildIndex(false)} />
            <${MenuItem} label=${PDC.t('gui.menu.index_project', null, 'Index project (with summaries)')} disabled=${!!j || !s.root} action=${() => confirmAiSummaries()} />
            <${MenuItem} label=${PDC.t('gui.menu.index_scope', null, 'Index scope (.pedacitoignore)\u2026')} disabled=${!s.root} action=${openIndexScopeModal} />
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
          <button id="cmdPaletteBtn" title=${PDC.t('gui.palette.btn_title', null, 'Open Command Palette (Ctrl/Cmd+K)')}
                  onClick=${openPalette}>\u2318K</button>
          <button id="runnerDrawerBtn" title=${PDC.t('gui.runner.btn_title', null, 'Open streaming Command Runner / Terminal drawer')}
                  disabled=${!s.root} onClick=${openRunnerDrawer}>\u25B6 ${PDC.t('gui.runner.btn', null, 'Runner')}</button>
          <button id="alertToggleBtn" class=${S.ui.webAlerts ? 'on' : ''}
                  aria-pressed=${S.ui.webAlerts ? 'true' : 'false'}
                  title=${PDC.t('gui.alerts.btn_title', null, 'Toggle desktop/tab attention alerts when runs finish or await permission')}
                  onClick=${toggleWebAlerts}>\uD83D\uDD14</button>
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
                    if (ok) stopGuiServer();
                  })}>${PDC.t('gui.exit', null, 'Exit')}</button>
        </div>
      </div>
      <div class="tb-row" id="tbRow2">
        <label class="tb-label" for="profile">${PDC.t('gui.profile', null, 'Profile')}</label>
        <${ProfileSelect} busy=${j} peek=${peekOn ? S.peek : null}
                          onChange=${(name) => switchProfile(name)} />
        ${profOffline ? html`<span class="chip warn" id="profileOfflineBadge" title=${PDC.t('gui.profile_offline_title', null, 'The server for this profile is currently unreachable; start it anytime.')}>\u26A0 ${PDC.t('gui.offline', null, 'offline')}</span>` : null}
        <${ThinkingSelect} busy=${j} />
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
                  onClick=${(e) => { if (s.root && !j) { if (e.shiftKey) confirmAiSummaries(); else buildIndex(false); } }}>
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

// ------------------------------------------------------- workspace pane ----
function WorkspacePane() {
  const s = S.status;
  const termRef = useRef(null);
  useEffect(() => {
    if (termRef.current && !RT.term) {
      RT.term = new Term(termRef.current);
      if (RT.pendingTermText !== null) {
        RT.term.reset(RT.pendingTermText);
        RT.pendingTermText = null;
      }
      if (RT.termBuf) { RT.term.write(RT.termBuf); RT.termBuf = ''; }
    }
  }, []);
  const tabs = [['files', PDC.t('gui.panel.files', null, 'Files')], ['runner', '\u25B6 ' + PDC.t('gui.run', null, 'Run')]]
    .concat(S.ws.pages.length ? [['preview', '\uD83C\uDF10 ' + PDC.t('gui.panel.preview', null, 'Preview')]] : [])
    .concat([['prompt', '\uD83E\uDDEA ' + PDC.t('gui.panel.prompt', null, 'Prompt')],
             ['trace', '\u2315 ' + PDC.t('gui.panel.trace', null, 'Trace')],
              ['campaign', '\u2691 ' + PDC.t('gui.panel.campaign', null, 'Campaign')],
             ['backups', PDC.t('gui.panel.backups', null, 'Backups')],
             ['logs', PDC.t('gui.panel.logs', null, 'Logs')]]);
  let tab = S.ws.tab;
  if (tab === 'preview' && !S.ws.pages.length) tab = 'runner';
  const all = S.ws.files || [];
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
          : tab === 'prompt' ? PDC.t('gui.prompt.subtitle', null, 'read-only \u00b7 hashes and counts, no prompt text')
          : tab === 'trace' ? PDC.t('gui.trace.subtitle', null, 'live \u00b7 spans, timings, prompts, KV cache')
          : tab === 'campaign' ? PDC.t('gui.campaign.subtitle', null, 'live \u00b7 DAG, leases, spend, operator actions')
          : tab === 'preview' ? 'read-only \u00B7 reloads when a run finishes'
          : 'live output'}
        </span>
        ${tab === 'logs' ? html`
          <label class="chk"><input type="checkbox" checked=${S.ui.termFollow}
                 onchange=${(e) => { S.ui.termFollow = e.target.checked; if (RT.term) { RT.term.follow = e.target.checked; if (e.target.checked) RT.term.schedule(); } }} />follow</label>
          <button class="ghost small" onClick=${() => clearTerm()}>Clear</button>` : null}
        <button class="ghost small" title="collapse / expand"
                onClick=${() => { S.ui.wsCollapsed = !S.ui.wsCollapsed; emit(); }}>${S.ui.wsCollapsed ? '\u25B2' : '\u25BC'}</button>
      </div>
      <div class="ws-body" id="wsFiles" hidden=${tab !== 'files'}>
        <div class="ws-tools">
          <input type="text" class="grow" placeholder=${PDC.t('gui.files.filter_ph', null, 'filter files\u2026')}
                 spellcheck="false" value=${S.ws.filter}
                 oninput=${(e) => { S.ws.filter = e.target.value; emit(); }} />
          <button class="small" disabled=${S.ws.loading || !s.root} title="rescan the project folder"
                  onClick=${() => loadFiles(true)}>\u27F3</button>
          <button class="small" id="indexScopeBtn" disabled=${!s.root}
                  title=${PDC.t('gui.index_scope.btn_title', null, 'Configure ignored folders and .pedacitoignore')}
                  onClick=${() => openIndexScopeModal()}>\u2699 ${PDC.t('gui.index_scope.btn', null, 'Scope')}</button>
        </div>
        <${WorkspaceFilesView} />
      </div>
      <div class="ws-body" id="wsPreview" hidden=${tab !== 'preview'}>
        ${tab === 'preview' ? html`<${WorkspacePreviewTab} />` : null}
      </div>
      <div class="ws-body" id="wsRunner" hidden=${tab !== 'runner'}>
        ${tab === 'runner' ? html`<${RunnerTabView} />` : null}
      </div>
      <div class="ws-body" id="wsTrace" hidden=${tab !== 'trace'}>
        ${tab === 'trace' ? html`<${TraceTab} />` : null}
      </div>
      <div class="ws-body" id="wsCampaign" hidden=${tab !== 'campaign'}>
        ${tab === 'campaign' ? html`<${CampaignTab} />` : null}
      </div>
      <div class="ws-body" id="wsPrompt" hidden=${tab !== 'prompt'}>
        <${WorkspacePromptTab} />
      </div>
      <div class="ws-body" id="wsBackups" hidden=${tab !== 'backups'}>
        <${WorkspaceBackupsTab} />
      </div>
      <div class="ws-body" id="wsLogs" hidden=${tab !== 'logs'}>
        <div id="term" ref=${termRef}
             onwheel=${() => { const el = termRef.current;
               if (RT.term && RT.term.follow && el && el.scrollTop + el.clientHeight < el.scrollHeight - 40) {
                 RT.term.follow = false; S.ui.termFollow = false; emit(); } }}></div>
      </div>
    </section>`;
}

// --------------------------------------------------------------------- app ---
function diffMode() {
  if (!S.review) return 'none';
  return S.ui.diffOpen ? 'expanded' : 'collapsed';
}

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
RT.loadTraceView = loadTraceView;
function TraceTab() {
  useEffect(() => { loadTraceView(); }, []);
  const View = PDC.TraceView;
  return View ? html`<${View} />`
    : html`<div class="tip">${PDC.t('gui.trace.loading_view', null, 'Loading the Trace inspector\u2026')}</div>`;
}
let campaignViewLoad = null;
function loadCampaignView() {
  if (!campaignViewLoad) {
    campaignViewLoad = import('./views/campaign.js').catch(() => {
      campaignViewLoad = null;
      PDC.toast(PDC.t('gui.campaign.load_failed', null, 'Could not load the Campaign cockpit.'), true);
    });
  }
  return campaignViewLoad;
}
function CampaignTab() {
  const mountRef = useRef(null);
  useEffect(() => {
    let view = null;
    let alive = true;
    loadCampaignView().then(() => {
      if (alive && mountRef.current && PDC.CampaignCockpit) view = PDC.CampaignCockpit(mountRef.current);
    });
    return () => {
      alive = false;
      if (view) view.destroy();
      if (mountRef.current) PDC.clear(mountRef.current);
    };
  }, []);
  return html`<div class="campaign-mount" ref=${mountRef}></div>`;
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
      ${S.connLost ? html`
        <div class="conn-banner" id="connBanner" role="status"
             style="padding:6px 14px;text-align:center;font-weight:600;background:var(--warning,#b45309);color:var(--primary-foreground,#fff);">
          ${PDC.t('gui.conn_lost', null, 'Disconnected \u2014 reconnecting\u2026')}
        </div>` : null}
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
            <input type="search" class="in-thread-search" id="inThreadSearch"
                   placeholder=${PDC.t('gui.search.placeholder', null, 'Search conversation (Ctrl+F)')}
                   value=${S.search.q}
                   oninput=${(e) => { S.search.q = e.target.value; emit(); }}
                   onKeyDown=${(e) => { if (e.key === 'Escape') { S.search.q = ''; emit(); e.target.blur(); } }}
                   title=${PDC.t('gui.search.title', null, 'Filter the conversation in place')} />
          </div>
          ${s.review && s.review.pending ? html`
            <div class="card review-staged-banner" id="reviewStagedBanner" role="region" aria-label=${PDC.t('gui.diff.review_staged', null, 'Review staged')}>
              <div class="row" style="align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                <div>
                  <b>${PDC.t('gui.diff.review_staged', null, 'Review staged')}</b>
                  ${(s.review.files || []).length ? html`<span class="muted small-text"> \u00B7 ${s.review.files.filter((f) => !f.source).length} ${PDC.t('gui.files_unit', null, 'file(s)')}</span>` : null}
                </div>
                <div class="row" style="gap:6px;">
                  <button class="small primary" id="reviewBannerApplyBtn" disabled=${!!S.ui.reviewBusy} onClick=${() => decide('apply')}>${S.ui.reviewBusy ? PDC.t('gui.diff.applying', null, 'Applying\u2026') : PDC.t('gui.diff.accept', null, 'Apply')}</button>
                  <button class="small danger" disabled=${!!S.ui.reviewBusy} id="reviewBannerRejectBtn" onClick=${() => decide('reject')}>${PDC.t('gui.diff.reject', null, 'Reject')}</button>
                  ${S.ui.reviewConflict ? html`<button class="small" disabled=${!!S.ui.reviewBusy} id="reviewBannerReloadBtn" onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>` : null}
                  <button class="small ghost" id="reviewBannerOpenBtn" onClick=${() => { S.ui.diffOpen = true; setView('diff'); emit(); }}>${PDC.t('gui.diff.open_review', null, 'Open review')}</button>
                </div>
              </div>
            </div>` : null}
          ${S.search.q ? html`<${SearchMessageList} />` : html`<${MessageList} />`}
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
      <${CommandPalette} />
    </div>`;
}

// --------------------------------------------------------------- settings ----
const IS_OPAQUE_PREVIEW_SANDBOX = (
  (typeof window !== 'undefined' && window.origin === 'null')
  || (typeof window !== 'undefined' && window.self !== window.top
      && String((window.location && window.location.pathname) || '').startsWith('/preview/'))
);

let settingsReady = false;
let settingsPromise = null;
let settingsLoadError = null;
function loadSettingsModule() {
  if (settingsReady) return Promise.resolve(true);
  if (!settingsPromise) {
    settingsPromise = import('./settings.js').then(() => {
      settingsReady = true;
      settingsLoadError = null;
      return true;
    }, (err) => {
      settingsLoadError = err;
      settingsPromise = null;
      return false;
    });
  }
  return settingsPromise;
}
if (!IS_OPAQUE_PREVIEW_SANDBOX) settingsPromise = loadSettingsModule();
function showSettingsOpenError(err) {
  const detail = (err && (err.message || String(err)))
    || PDC.t('errors.unknown', null, 'Something went wrong.');
  const msg = PDC.t('gui.settings_load_failed', { detail: detail },
    'Could not open Settings: ' + detail);
  if (PDC.toast) PDC.toast(msg, true);
  if (PDC.modal) {
    PDC.modal(PDC.t('gui.settings', null, 'Settings'),
      h('div', { id: 'settingsLoadError', class: 'note-box err', role: 'alert', text: msg }),
      [{ label: PDC.t('common.close', null, 'Close') }], { narrow: true });
  }
}
function callSettings(opts) {
  if (settingsReady && PDC.openSettings) { PDC.openSettings(opts); return; }
  if (IS_OPAQUE_PREVIEW_SANDBOX) {
    showSettingsOpenError(new Error('Settings are unavailable in this preview sandbox.'));
    return;
  }
  loadSettingsModule().then((loaded) => {
    if (loaded && PDC.openSettings) { PDC.openSettings(opts); return; }
    showSettingsOpenError(loaded
      ? new Error('PDC.openSettings is unavailable.')
      : (settingsLoadError || new Error('Settings module failed to load.')));
  });
}

// ------------------------------------------------------------------- boot ----
function initViewState() {
  if (S.ui.view) document.body.dataset.view = S.ui.view;
}

if (!IS_OPAQUE_PREVIEW_SANDBOX) {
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
  if (typeof window !== 'undefined' && window.visualViewport) {
    const syncVvh = () => {
      try {
        document.documentElement.style.setProperty('--vvh', window.visualViewport.height + 'px');
      } catch (e) {}
    };
    syncVvh();
    window.visualViewport.addEventListener('resize', syncVvh);
    window.visualViewport.addEventListener('scroll', syncVvh);
  }
  loadI18n();
  loadActiveTheme();
  loadSnapshot();
  setInterval(() => { if (!document.hidden) refreshState(); }, 2500);
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey
        && (e.key === 'k' || e.key === 'K')) {
      const blockingModal = document.querySelector('.overlay:not(.pal-overlay)');
      if (!blockingModal) {
        e.preventDefault();
        if (S.ui.paletteOpen) closePalette();
        else openPalette();
        return;
      }
    }
    if (e.key === 'Escape' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (e.defaultPrevented) return;
      if (S.ui.paletteOpen) {
        e.preventDefault();
        closePalette();
        return;
      }
      const j = job();
      const busyUi = document.querySelector('.overlay, #ctxMenu, #modeMenu, #optsBox');
      const inSearch = document.activeElement && document.activeElement.id === 'inThreadSearch' && S.search.q;
      const forceReady = isForceStopReady(j);
      if (j && (!j.cancelled || forceReady) && !busyUi && !inSearch && !S.ui.suggest && !S.ui.slashSuggest && !S.ui.optsOpen) {
        e.preventDefault();
        stop(forceReady);
        return;
      }
    }
    const reloadKey = e.key === 'F5'
      || ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && (e.key === 'r' || e.key === 'R'));
    if (!reloadKey) {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey
          && (e.key === 'f' || e.key === 'F')) {
        const el = document.activeElement;
        const typing = el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA'
          || (el.tagName === 'SELECT'));
        if (!typing) {
          e.preventDefault();
          const box = $('inThreadSearch');
          if (box) { box.focus(); box.select(); }
        }
      }
      return;
    }
    e.preventDefault();
    window.location.reload();
  });
  window.addEventListener('storage', (e) => {
    if (!e) return;
    if (e.key === 'pedacito_lang' && e.newValue) PDC.setLang(e.newValue, false);
    else if (e.key === 'pedacito_settings_sync') { loadI18n(); loadActiveTheme(); refreshState(); }
  });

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
}


export { $, HOW_TOPICS, HowPane, LiveStreamDrawer, MODES, MODE_ORDER, OPTS, PDC, PLAN_HINT, RT, S, add, applyStatus, askHow, btwClose, btwToggle, buildIndex, callSettings, cancelPendingAttachments, captureComposerOrigin, clear, clearHow, clearScopedDraft, composerHeightNow, consolidateSession, consumeCancelledAttachNotice, copyText, currentScope, diffMode, dismissUpdateReminder, dragComposer, emit, eventsUrl, fireWebNotification, h, handleSideCommand, helpClose, helpToggle, imageGenDialog, inputEl, isComposerOriginMatch, isForceStopReady, isNewerVersion, isReminderDismissed, job, jobActive, loadFiles, loadPlan, loadPromptReport, loadReview, loadRunnerTargets, loadSnapshot, lsGet, lsSet, md, newGuiSession, newThread, openPreviewTab, openProject, openSetting, opt, refreshState, registerPendingAttach, resolveTerminalStatus, retrySteer, runAsTaskFromConfirm, runAutoAnyway, saveOpts, scheduleModeCheck, send, setAllowSubagents, setAutoRoute, setComposerH, setHighContrast, setPostEditVerify, setPromptDraft, setReasoningEffort, setThinkingLevel, setTitleAttention, setView, ssGet, ssSet, stop, stopButtonLabel, stopButtonTitle, switchGuiSession, switchProfile, switchToTaskMode, toggleComposer, toggleWebAlerts, unregisterPendingAttach, useForceStopReady, writeDraft };
