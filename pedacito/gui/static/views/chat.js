// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Chat transcript, message cards and the composer.

import { html, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../vendor.js';
import { $, MODES, MODE_ORDER, OPTS, PDC, PLAN_HINT, RT, S, add, btwClose, btwToggle, buildIndex, callSettings, captureComposerOrigin, clearScopedDraft, composerHeightNow, consumeCancelledAttachNotice, copyText, currentScope, dismissUpdateReminder, dragComposer, emit, h, handleSideCommand, helpToggle, imageGenDialog, isComposerOriginMatch, isInternalBootJob, isNewerVersion, isReminderDismissed, job, jobActive, liveTelemetryOf, liveTokenText, liveCostText, lsSet, md, opt, projectOpenInfo, refreshState, registerPendingAttach, rememberComposerSelection, restoreComposerEditor, retrySteer, runAsTaskFromConfirm, runAutoAnyway, saveOpts, scheduleModeCheck, selectComposerMode, send, setAllowSubagents, setAutoRoute, setCriticPass, setCriticProfile, setComposerH, setPostEditVerify, setPromptDraft, setView, stop, stopButtonLabel, stopButtonTitle, switchToTaskMode, toggleComposer, unregisterPendingAttach, useForceStopReady, writeDraft } from '../app.js';
import { scopeKey } from './sessions.js';
import { AGENT_ACTIVE, CHILD_ACTIVE, SUBAGENT_TERMINAL, SubagentCard, agentsDialog } from './agents.js';
import { securityPreflight } from './dialogs.js';
import { composerControl, loopPill, RunControls } from './controls.js';
import { decide, reloadReview } from './review.js';
import { openProject, refreshLiveAgents, startNewProject, startRun } from './workspace.js';
import { UsageEvidence } from './usage.js';

const MAX_COMPOSE_TEXT_CHARS = 60000;
const MAX_GUI_BODY_BYTES = 60 * 1024 * 1024;

function looksLikeScratchpadEdit(rawText) {
  const text = String(rawText || '').trim();
  if (!text) return false;
  if (/^\/(?:ask|how)\b/i.test(text)) return false;
  if (/^\/(?:task|auto|plan)\b/i.test(text)) return true;
  const low = text.toLowerCase();
  if (/^\s*¿/.test(text)) return false;
  if (/(?:^|\b)(?:what\s+if|what\s+is|what\s+are|how\s+does|how\s+do|how\s+to|why\s+does|why\s+is|explain|describe|tell\s+me\s+about|qu[eé]\s+es|c[oó]mo\s+funciona|por\s+qu[eé]|expl[ií]ca(?:me)?|cu[eé]ntame)(?!\w)/i.test(low)) {
    return false;
  }
  if (/\?\s*$/.test(text) && !/^\s*(?:please\s+)?(?:add|create|implement|fix|update|edit|change|write|remove|delete|rename|move|refactor|build|apply|patch|modify|arregla|corrige|agrega|a[ñn]ade|crea|implementa|actualiza|edita|cambia|escribe|elimina|borra)\b/i.test(low)) {
    return false;
  }
  if (/(?:^|\b)(?:do\s+not|don't|dont|never|without)\s+(?:change|edit|modify|touch|write|delete|remove|run)\b/i.test(low)
      || /(?:^|\b)(?:no\s+(?:cambies|modifiques|edites|toques|escribas|borres|elimines)|sin\s+(?:modificar|editar|cambiar|tocar)|s[oó]lo\s+explica)\b/i.test(low)) {
    return false;
  }
  return /^\s*(?:please\s+)?(?:add|create|implement|fix|update|edit|change|write|remove|delete|rename|move|refactor|build|apply|patch|modify|replace|wire|integrate|migrate|install|make\s+a\s+plan|plan\s+(?:the|a|how)|arregla|corrige|agrega|a[ñn]ade|crea|implementa|actualiza|edita|cambia|escribe|elimina|borra|renombra|mueve|refactoriza|construye|aplica|modifica|mejora|ajusta|planifica|[h]az(?:me)?\s+un\s+plan)\b/i.test(low);
}

function askScratchpadProjectChoice(draftText) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const es = PDC.lang === 'es';
    const msg = es
      ? 'No hay ningún proyecto abierto en el Scratchpad. Abre una carpeta de proyecto o crea un proyecto nuevo para editar código (tu borrador se conservará).'
      : 'No project is open in Scratchpad. Open a project folder or create a new project to edit files — your draft will be kept.';
    PDC.modal(
      es ? 'Se requiere un proyecto para editar' : 'Project needed for edits',
      h('div', {}, h('p', { style: 'margin:0', text: msg })),
      [
        { label: PDC.personaLabel('cancel', 'Cancel'), title: PDC.picardTitle('Cancel') || null, onclick: () => done('cancel') },
        { label: es ? 'Preguntar solo lectura' : 'Ask read-only', onclick: () => done('ask') },
        { label: es ? 'Crear proyecto…' : 'Create project…', onclick: () => done('new') },
        { label: es ? 'Abrir proyecto…' : 'Open project…', primary: true, onclick: () => done('open') },
      ],
      { wide: true, onClose: () => done('cancel') }
    );
  }).then((choice) => {
    if (choice === 'new') { startNewProject(); return 'handled'; }
    if (choice === 'open') {
      PDC.browse({
        title: PDC.t('gui.browse_dialog_title', null, 'Choose a project folder'),
        start: '',
        pickLabel: PDC.t('gui.browse_pick', null, 'Open this folder'),
        onPick: (p) => {
          if (!p) return;
          RT.pendingCarryDraft = { targetRoot: p, text: draftText };
          openProject(p, S.ui.pendingProfile || '');
        },
      });
      return 'handled';
    }
    if (choice === 'ask') return 'ask';
    return 'cancel';
  });
}

function composeTextPreview(text, attachments) {
  const parts = [];
  const t = String(text || '').trim();
  if (t) parts.push(t);
  const files = [];
  (attachments || []).forEach((a) => {
    if (!a || a.kind === 'image') return;
    const name = String(a.name || 'attachment');
    const body = String(a.text || '').trim();
    if (body) {
      parts.push('--- attached file: ' + name + ' ---\n' + body);
      files.push({ name, chars: body.length, lines: body.split(/\r?\n/).length });
    }
  });
  const combined = parts.join('\n\n');
  const totalChars = combined.length;
  const retainedText = combined.slice(0, MAX_COMPOSE_TEXT_CHARS);
  const retainedLines = retainedText ? retainedText.split(/\r?\n/).length : 0;
  const totalLines = combined ? combined.split(/\r?\n/).length : 0;
  return {
    combined,
    totalChars,
    retainedChars: Math.min(totalChars, MAX_COMPOSE_TEXT_CHARS),
    droppedChars: Math.max(0, totalChars - MAX_COMPOSE_TEXT_CHARS),
    retainedLines,
    totalLines,
    droppedLines: Math.max(0, totalLines - retainedLines),
    files,
  };
}

function askTruncatedInputDecision(preview) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const es = PDC.lang === 'es';
    const pct = preview.totalChars > 0
      ? Math.max(1, Math.round((preview.retainedChars / preview.totalChars) * 100))
      : 100;
    const fileSummary = (preview.files || []).map((f) =>
      f.name + ': ' + PDC.fmtInt(f.chars) + ' chars, ' + PDC.fmtInt(f.lines) + (es ? ' filas/líneas' : ' lines')
    ).join('\n');
    const body = h('div', {},
      h('p', {
        style: 'margin:0 0 8px',
        text: es
          ? 'La entrada combinada tiene ' + PDC.fmtInt(preview.totalChars) + ' caracteres y supera el límite de ' + PDC.fmtInt(MAX_COMPOSE_TEXT_CHARS) + ' caracteres.'
          : 'Combined input is ' + PDC.fmtInt(preview.totalChars) + ' characters, which exceeds the ' + PDC.fmtInt(MAX_COMPOSE_TEXT_CHARS) + '-character send limit.',
      }),
      h('div', { class: 'note-box small-text', style: 'margin:0 0 8px;white-space:pre-wrap' },
        (es ? 'Rango retenido: caracteres 1–' : 'Retained range: characters 1\u2013')
        + PDC.fmtInt(preview.retainedChars) + ' / ' + PDC.fmtInt(preview.totalChars)
        + ' (~' + pct + '%, '
        + (es ? 'líneas 1–' : 'lines 1\u2013') + PDC.fmtInt(preview.retainedLines) + ' / ' + PDC.fmtInt(preview.totalLines)
        + ').\n'
        + (es ? 'Omitidos al final: ' : 'Omitted trailing content: ')
        + PDC.fmtInt(preview.droppedChars) + ' chars (' + PDC.fmtInt(preview.droppedLines)
        + (es ? ' líneas).' : ' lines).')
        + (fileSummary ? '\n\n' + fileSummary : '')
      ),
      h('p', {
        class: 'muted small-text',
        style: 'margin:0',
        text: es
          ? 'Las filas o líneas finales (como el cierre de un CSV) NO llegarán al modelo si se recorta. Cancela para reducir la entrada o usa análisis local exacto.'
          : 'Trailing rows/lines (such as the end of a CSV) will NOT be seen by the model if clipped. Cancel to narrow the input or analyze the full file locally.',
      })
    );
    PDC.modal(
      es ? 'Entrada supera el límite de 60.000 caracteres' : 'Input exceeds 60,000-character limit',
      body,
      [
        { label: es ? 'Cancelar y reducir entrada' : 'Cancel & narrow input', primary: true, onclick: () => done(false) },
        { label: es ? 'Enviar recortado (primeros 60.000 chars)' : 'Send clipped (first 60,000 chars)', danger: true, onclick: () => done(true) },
      ],
      { wide: true, onClose: () => done(false) }
    );
  });
}

function profileSupportsVision(s, profileName) {
  s = s || S.status || {};
  const prof = String(profileName || s.profile || s.default_profile || '').trim();
  const cal = (s.calibration || {})[prof] || {};
  const cat = (s.profile_catalog || {})[prof]
    || (Array.isArray(s.profile_details) ? s.profile_details.find((d) => d && d.name === prof) : null)
    || {};
  const model = String((s.profile_models || {})[prof] || cat.model || s.model || '').trim();
  if (cal.is_image_model || cat.is_image_model || cal.modality === 'image' || cat.modality === 'image') {
    return { ok: false, reason: 'image_generator', model, profile: prof };
  }
  // Authoritative server labels (e.g. ["chat","vision","tool-calling"]) win
  // over model-name heuristics: qwen3_5-4b-3d-coder-q8-0 is vision-capable
  // even though its id has no vendor vision marker.
  const rawLabels = cat.labels != null ? cat.labels : cal.labels;
  let serverLabels = [];
  if (Array.isArray(rawLabels)) serverLabels = rawLabels.map((x) => String(x).trim().toLowerCase()).filter(Boolean);
  else if (typeof rawLabels === 'string') serverLabels = rawLabels.split(',').map((x) => x.trim().toLowerCase()).filter(Boolean);
  if (serverLabels.length) {
    const canSee = serverLabels.some((x) => x === 'vision' || x === 'multimodal' || x.indexOf('vision') >= 0);
    return { ok: canSee, reason: canSee ? 'server_labels' : 'text_only', model, profile: prof };
  }
  if (typeof cat.vision === 'boolean') return { ok: cat.vision, reason: cat.vision ? 'catalog' : 'text_only', model, profile: prof };
  if (typeof cal.vision === 'boolean') return { ok: cal.vision, reason: cal.vision ? 'calibration' : 'text_only', model, profile: prof };
  const caps = cal.capabilities || cat.capabilities || (cal.card_choices && cal.card_choices.capabilities) || null;
  if (caps && typeof caps.images === 'boolean') return { ok: caps.images, reason: caps.images ? 'capabilities' : 'text_only', model, profile: prof };
  if (typeof cal.images === 'boolean') return { ok: cal.images, reason: cal.images ? 'capabilities' : 'text_only', model, profile: prof };
  const specs = Array.isArray(cat.specialties) ? cat.specialties : [];
  if (specs.some((x) => /vision|multimodal/i.test(String(x)))) return { ok: true, reason: 'specialty', model, profile: prof };
  const hay = (model + ' ' + prof).toLowerCase();
  const VISION_RE = /(?:^|[-_/.:\s])(vl|vision|multimodal|pixtral|llava|internvl|minicpm-[ov]|gemma-?3|gemma-?4|gpt-4o|gpt-4\.1|gpt-5|o3|o4|claude-3|claude-sonnet-4|claude-opus-4|claude-haiku-4|gemini-1\.5|gemini-2|gemini-3|qwen[\d.]*-vl|llama-3\.2-\d+b-vision|llama-4)(?=$|[-_/.:\s0-9])/i;
  if (VISION_RE.test(hay)) return { ok: true, reason: 'model_name', model, profile: prof };
  if (model || prof) return { ok: false, reason: 'text_only', model, profile: prof };
  return { ok: false, reason: 'unknown', model, profile: prof };
}

function wireAttachmentItem(a) {
  if (!a || typeof a !== 'object') return a;
  if (a.kind === 'image') {
    const out = {
      kind: 'image',
      name: String(a.name || 'image.png'),
      mime: String(a.mime || 'image/png'),
      bytes: Number(a.bytes || 0),
    };
    if (a.data_b64) out.data_b64 = a.data_b64;
    else if (a.data_url) {
      const idx = String(a.data_url).indexOf(',');
      out.data_b64 = idx >= 0 ? String(a.data_url).slice(idx + 1) : String(a.data_url);
    }
    if (a.thumb) out.thumb = a.thumb;
    return out;
  }
  return { name: String(a.name || 'attachment'), text: String(a.text || '') };
}

function estimateJsonBytes(obj) {
  try {
    const json = JSON.stringify(obj);
    if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(json).length;
    return json.length * 2;
  } catch (e) { return 0; }
}

function hasRedactedPlaceholder(text) {
  return /\[REDACTED\]|<REDACTED_SECRET>|\*\*\*REDACTED\*\*\*/.test(String(text || ''));
}

function restoreRedactedQueueText(editedText, displayText, rawText) {
  const edited = String(editedText == null ? '' : editedText);
  const display = String(displayText == null ? '' : displayText);
  const raw = String(rawText == null ? '' : rawText);
  if (!raw || !hasRedactedPlaceholder(edited)) return edited;
  const rx = /(\[REDACTED\]|<REDACTED_SECRET>|\*\*\*REDACTED\*\*\*)/g;
  let m, last = 0;
  const parts = [];
  while ((m = rx.exec(display)) !== null) {
    parts.push({ literal: display.slice(last, m.index), placeholder: m[0] });
    last = m.index + m[0].length;
  }
  const tail = display.slice(last);
  if (!parts.length) return edited;
  let rawPos = 0;
  const secretValues = [];
  for (let i = 0; i < parts.length; i += 1) {
    const lit = parts[i].literal;
    const hit = lit ? raw.indexOf(lit, rawPos) : rawPos;
    if (hit < 0) return edited;
    const secretStart = hit + lit.length;
    let secretEnd = raw.length;
    if (i + 1 < parts.length) {
      const nextLit = parts[i + 1].literal;
      const nextHit = nextLit ? raw.indexOf(nextLit, secretStart) : -1;
      if (nextHit < 0) return edited;
      secretEnd = nextHit;
      rawPos = nextHit;
    } else if (tail) {
      const tailHit = raw.lastIndexOf(tail);
      if (tailHit < secretStart) return edited;
      secretEnd = tailHit;
    }
    secretValues.push({ placeholder: parts[i].placeholder, secret: raw.slice(secretStart, secretEnd) });
  }
  let idx = 0;
  return edited.replace(rx, (ph) => {
    while (idx < secretValues.length && secretValues[idx].placeholder !== ph) idx += 1;
    if (idx < secretValues.length) return secretValues[idx++].secret;
    return ph;
  });
}

let inputEl = null;


// SessionStore: the branching-session tree and the Ask/Scratchpad 1-click
// handoff ("Send to Task" / "Send to Auto"). Backed by gui/server.py routes:
// GET /api/sessions (tree/list) and POST /api/sessions/<id>/handoff.
// These are plain functions (not top-level `PDC.*` assignments) so the bodies
// defer the `PDC` reference: app.js and chat.js import each other in a cycle,
// and a top-level reference here would hit `PDC` before it initialises.
function sessionsTree() { return PDC.api('/api/sessions', undefined, 'GET'); }

function sessionsHandoff(sessionId, targetMode) {
  return PDC.api('/api/sessions/' + encodeURIComponent(sessionId || '') + '/handoff',
    { session_id: sessionId || '', target_mode: targetMode || 'task' }, 'POST');
}

function HandoffButtons(sessionId) {
  const toTask = () => sessionsHandoff(sessionId, 'task').then((p) => {
    if (p && p.ok && p.prompt) setPromptDraft(p.prompt, 'task');
    else PDC.toast(PDC.t('gui.sessions.handoff.failed', null, 'Handoff failed.'), true);
  });
  const toAuto = () => sessionsHandoff(sessionId, 'auto').then((p) => {
    if (p && p.ok && p.prompt) setPromptDraft(p.prompt, 'auto');
    else PDC.toast(PDC.t('gui.sessions.handoff.failed', null, 'Handoff failed.'), true);
  });
  if (!sessionId) return null;
  return html`
    <div class="row handoff-row" style="gap:6px; margin-top:4px">
      <button class="small" onClick=${toTask}>${PDC.t('gui.sessions.handoff.to_task', null, 'Send to Task')}</button>
      <button class="small" onClick=${toAuto}>${PDC.t('gui.sessions.handoff.to_auto', null, 'Send to Auto')}</button>
    </div>`;
}


const stick = { current: true };


const MAX_IMAGE_ATTACH_BYTES = 10 * 1024 * 1024;


const MAX_IMAGE_ATTACHMENTS = 4;


const ALLOWED_IMAGE_MIMES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif']);


function inferImageMime(f) {
  const raw = String((f && f.type) || '').toLowerCase();
  if (ALLOWED_IMAGE_MIMES.has(raw)) return raw;
  const m = /\.(png|jpe?g|webp|gif)$/i.exec((f && f.name) || '');
  if (!m) return '';
  const ext = m[1].toLowerCase();
  return ext === 'jpg' || ext === 'jpeg' ? 'image/jpeg'
    : ext === 'webp' ? 'image/webp'
    : ext === 'gif' ? 'image/gif'
    : 'image/png';
}


function makeImageThumb(dataUrl, maxDim) {
  return new Promise((resolve) => {
    try {
      const img = new Image();
      img.onload = () => {
        try {
          const scale = Math.min(1, maxDim / Math.max(img.width || 1, img.height || 1));
          const w = Math.max(1, Math.round((img.width || maxDim) * scale));
          const h = Math.max(1, Math.round((img.height || maxDim) * scale));
          const canvas = document.createElement('canvas');
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext('2d');
          if (!ctx) { resolve(''); return; }
          ctx.drawImage(img, 0, 0, w, h);
          const out = canvas.toDataURL('image/webp', 0.72) || canvas.toDataURL('image/jpeg', 0.72);
          resolve(out && out.length <= 36000 ? out : '');
        } catch (e) { resolve(''); }
      };
      img.onerror = () => resolve('');
      img.src = dataUrl;
    } catch (e) { resolve(''); }
  });
}


let attachSeq = 0;

function _replacePendingSlot(seq, nextItem) {
  const idx = S.attachments.findIndex((a) => a && a._seq === seq);
  if (idx >= 0) {
    S.attachments[idx] = nextItem;
    return true;
  }
  return false;
}

function _removePendingSlot(seq) {
  const idx = S.attachments.findIndex((a) => a && a._seq === seq);
  if (idx >= 0) {
    S.attachments.splice(idx, 1);
    return true;
  }
  return false;
}

function attachFiles(files) {
  const origin = captureComposerOrigin();
  let imgCount = S.attachments.filter((a) => a && a.kind === 'image').length;
  Array.prototype.forEach.call(files || [], (f) => {
    const detectedMime = inferImageMime(f);
    if (detectedMime) {
      if (imgCount >= MAX_IMAGE_ATTACHMENTS) {
        PDC.toast(PDC.t('gui.attach.image_limit', { max: MAX_IMAGE_ATTACHMENTS },
          'Up to ' + MAX_IMAGE_ATTACHMENTS + ' images can be attached at once.'), true);
        return;
      }
      if (f.size > MAX_IMAGE_ATTACH_BYTES) {
        PDC.toast(PDC.t('gui.attach.image_too_large', { name: f.name || 'image', max: 10 },
          (f.name || 'image') + ' is larger than 10 MB.'), true);
        return;
      }
      imgCount += 1;
      const seq = ++attachSeq;
      const fname = f.name || ('image.' + (detectedMime.split('/')[1] || 'png'));
      const placeholder = {
        kind: 'image',
        _pending: true,
        _seq: seq,
        name: fname,
        mime: detectedMime,
        bytes: f.size || 0,
      };
      S.attachments.push(placeholder);
      emit();
      const reader = new FileReader();
      const pendingInfo = { reader, scopeKey: origin.scopeKey, name: fname, cancelled: false };
      registerPendingAttach(seq, pendingInfo);
      reader.onload = () => {
        unregisterPendingAttach(seq);
        if (pendingInfo.cancelled || !isComposerOriginMatch(origin)) return;
        const dataUrl = String(reader.result || '');
        if (!dataUrl.startsWith('data:')) {
          _removePendingSlot(seq);
          emit();
          return;
        }
        const comma = dataUrl.indexOf(',');
        const dataB64 = comma >= 0 ? dataUrl.slice(comma + 1) : '';
        // I2: store ONE image representation (data_b64, never duplicate data_url).
        const item = {
          kind: 'image',
          name: fname,
          mime: detectedMime,
          data_b64: dataB64,
          bytes: f.size || 0,
          thumb: ''
        };
        if (!_replacePendingSlot(seq, item)) return;
        emit();
        makeImageThumb(dataUrl, 72).then((thumb) => {
          if (pendingInfo.cancelled || !isComposerOriginMatch(origin)) return;
          if (thumb) { item.thumb = thumb; emit(); }
        });
      };
      reader.onerror = () => {
        unregisterPendingAttach(seq);
        if (!pendingInfo.cancelled && isComposerOriginMatch(origin)) {
          _removePendingSlot(seq);
          emit();
        }
      };
      reader.onabort = () => {
        unregisterPendingAttach(seq);
        if (!pendingInfo.cancelled && isComposerOriginMatch(origin)) {
          _removePendingSlot(seq);
          emit();
        }
      };
      reader.readAsDataURL(f);
      return;
    }
    if (f.size > 400000) { PDC.toast(f.name + ' is larger than 400 KB.', true); return; }
    const seq = ++attachSeq;
    const fname = f.name || 'attachment';
    S.attachments.push({ _pending: true, _seq: seq, name: fname, text: '' });
    emit();
    const pendingInfo = { reader: null, scopeKey: origin.scopeKey, name: fname, cancelled: false };
    registerPendingAttach(seq, pendingInfo);
    f.text().then((t) => {
      unregisterPendingAttach(seq);
      if (pendingInfo.cancelled || !isComposerOriginMatch(origin)) return;
      if (t.indexOf('\u0000') >= 0) {
        _removePendingSlot(seq);
        PDC.toast(fname + ' looks binary.', true);
        emit();
        return;
      }
      _replacePendingSlot(seq, { name: fname, text: t });
      emit();
    }, () => {
      unregisterPendingAttach(seq);
      if (!pendingInfo.cancelled && isComposerOriginMatch(origin)) {
        _removePendingSlot(seq);
        emit();
      }
    });
  });
}


function handlePromptPaste(e) {
  const cd = e.clipboardData;
  if (!cd) return;
  const imgs = [];
  if (cd.items && cd.items.length) {
    for (let i = 0; i < cd.items.length; i += 1) {
      const it = cd.items[i];
      if (it && it.kind === 'file') {
        const file = it.getAsFile();
        if (file && (ALLOWED_IMAGE_MIMES.has(String(it.type || '').toLowerCase()) || inferImageMime(file))) {
          imgs.push(file);
        }
      }
    }
  } else if (cd.files && cd.files.length) {
    for (let i = 0; i < cd.files.length; i += 1) {
      const file = cd.files[i];
      if (file && inferImageMime(file)) {
        imgs.push(file);
      }
    }
  }
  if (imgs.length) {
    e.preventDefault();
    attachFiles(imgs);
  }
}


function ChatStatusAnnouncer() {
  const raw = job();
  const j = isInternalBootJob(raw) ? null : raw;   // WP-91101: boot jobs are not chat runs
  const s = S.status || {};
  const [text, setText] = useState('');
  const prevJobRef = useRef(0);
  const lastAtRef = useRef(0);
  useEffect(() => {
    const jid = j ? Number(j.id || 0) : 0;
    const prevId = prevJobRef.current;
    const now = Date.now();
    if (jid && jid !== prevId) {
      prevJobRef.current = jid;
      if (now - lastAtRef.current >= 1500) {
        lastAtRef.current = now;
        setText(PDC.t('gui.a11y.run_started', { title: j.title || 'task' }, 'Run started: ' + (j.title || 'task')));
      }
    } else if (!jid && prevId) {
      prevJobRef.current = 0;
      const term = String(s.terminal_status || '').toLowerCase();
      const failed = term === 'failed' || term === 'error' || !!s.error;
      if (now - lastAtRef.current >= 1500) {
        lastAtRef.current = now;
        setText(failed
          ? PDC.t('gui.a11y.run_failed', null, 'Run failed')
          : PDC.t('gui.a11y.run_finished', null, 'Run finished'));
      }
    }
  }, [j && j.id, s.terminal_status, s.error]);
  return html`<div id="chatStreamStatus" class="sr-only" role="status" aria-live="polite" aria-atomic="true">${text}</div>`;
}

// WP-91102A Slice 2B-2 (Calm Workspace): explicit inline "Thinking…" indicator
// inside the chat stream (not only the side Activity panel). Shown while a
// non-boot job is active and has not reached a terminal state; it clears
// cleanly when the job finishes, errors, is stopped/cancelled, or when
// S.status.job becomes null. Independent of #liveInlineCard — both may be
// visible simultaneously while running.
function ChatThinking() {
  const rawJob = job();
  const j = isInternalBootJob(rawJob) ? null : rawJob;   // WP-91101: boot jobs are not chat runs
  if (!j || j.cancelled) return null;
  const term = String(j.terminal_status || '').toLowerCase();
  if (term) return null;
  return html`
    <div class="chat-thinking" id="chatThinking" role="status" aria-live="polite">
      <span class="chat-thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span>
      <span class="chat-thinking-label">${PDC.t('gui.chat.thinking', null, 'Thinking\u2026')}</span>
    </div>`;
}

function MessageList() {
  const listRef = useRef(null);
  const rawJob = job();
  const j = isInternalBootJob(rawJob) ? null : rawJob;   // WP-91101: boot jobs must not hide the welcome screen
  useEffect(() => {
    const el = listRef.current;
    const want = S.pendingScroll;
    if (el && want && want.sid === S.activeSessionId && S.msgs.length) {
      // A tab switch: put this session's transcript back where it was left.
      S.pendingScroll = null;
      el.scrollTop = want.top;
      stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
    } else if (el && stick.current && (S.msgs.length || j)) {
      // Follow new output, but never on the fresh welcome screen (WP-9805B):
      // jumping to the bottom clipped the .hello bullets off the top edge.
      el.scrollTop = el.scrollHeight;
    }
  }, [S.msgTick, j && j.id, j && j.live_updated, j && (j.tool_timeline || []).length]); // never hijack
  const onscroll = () => {
    const el = listRef.current;
    stick.current = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 90;
  };
  const msgs = S.msgs;
  return [
    html`<${ChatStatusAnnouncer} key="announcer" />`,
    html`
      <div id="messages" ref=${listRef} role="log" aria-live="polite" aria-relevant="additions"
           aria-label=${PDC.t('gui.a11y.chat_transcript', null, 'Chat transcript')} onscroll=${onscroll}>
        ${!msgs.length && !j ? html`<${Hello}/>` : null}
        ${msgs.map((m) => {
          const live = m.role === 'stream' || m.role === 'activity';
          return html`<${MessageView} key=${String(m.id) + ':' + (live ? 'live' : 'settled')} m=${m}/>`;
        })}
        <${LiveInlineActivity} />
        <${ChatThinking} />
      </div>`,
  ];
}


function Hello() {
  const s = S.status;
  const info = s.update;
  const dismissedVer = S.ui.updateDismissed;
  const updateBannerShowing = !!(info && info.update_available
    && (!dismissedVer || isNewerVersion(info.latest, dismissedVer)));
  const showDevReminder = s.show_update_reminder !== false
    && !updateBannerShowing
    && !isReminderDismissed(S.ui.reminderDismissedAt);
  const checkFromWelcome = () => {
    if (S.ui.reminderChecking) return;
    S.ui.reminderChecking = true;
    emit();
    PDC.api('/api/update/check', {}).then((j) => {
      S.ui.reminderChecking = false;
      const u = j && j.update;
      if (u && u.detail === 'disabled') {
        PDC.toast(PDC.t('gui.update.disabled_toast', null, 'Update checks are disabled (check_for_updates = false).'));
      } else if (u && u.ok && u.update_available) {
        PDC.toast(PDC.t('gui.update.available', { version: u.latest }, 'Pedacito v' + u.latest + ' is available'));
      } else if (u && u.ok) {
        PDC.toast(PDC.t('gui.update.up_to_date_toast', null, 'Pedacito is up to date.'));
      } else {
        PDC.toast(PDC.t('gui.update.offline_toast', null, 'Could not reach PyPI right now.'));
      }
      refreshState();
    }, () => {
      S.ui.reminderChecking = false;
      emit();
    });
  };
  return html`
    <div class="hello">
      <h3>Welcome to pedacito</h3>
      <div>A small local model, working on a codebase bigger than its window.</div>
      <ul>
        <li><b>Build / Edit</b> (default) answers read-only questions cleanly and applies verified edits when you request changes.</li>
        <li><b>Plan / Ask</b> answers and drafts plans strictly read-only \u2014 nothing is written.</li>
        <li><b>Auto</b> plans a goal and works through the checklist (Power options).</li>
        <li><b>New</b> starts a project from scratch.</li>
        <li><b>How ?</b> explains CLI commands, GUI paths and settings.</li>
      </ul>
      ${s.needs_setup
        ? html`<button class="primary" onClick=${() => callSettings()}>Set up your model server</button>`
        : 'Open a project above (Browse\u2026 helps).'}
      ${showDevReminder ? html`
        <div class="note-box small-text" id="activeDevReminder" style="margin-top:12px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="grow">${PDC.t('gui.update.active_dev_tip', null,
            'Tip: Pedacito is in active development with frequent bug fixes and updates \u2014 run `pedacito update` regularly to stay current.')}</span>
          <button class="small" disabled=${!!S.ui.reminderChecking} onClick=${checkFromWelcome}>
            ${S.ui.reminderChecking
              ? PDC.t('gui.update.checking', null, 'Checking\u2026')
              : PDC.t('gui.update.check_btn', null, 'Check for updates')}</button>
          <button class="ghost small" title=${PDC.t('gui.update.dismiss_reminder_title', null, 'hide this reminder for 7 days')}
                  onClick=${dismissUpdateReminder}>\u2715</button>
        </div>` : null}
    </div>`;
}


const LONG_MSG_CHARS = 800;
const LONG_MSG_LINES = 12;

function isLongMsgText(text) {
  const s = String(text || '');
  if (s.length > LONG_MSG_CHARS) return true;
  let lines = 1;
  for (let i = 0; i < s.length; i += 1) {
    if (s.charCodeAt(i) === 10 && ++lines > LONG_MSG_LINES) return true;
  }
  return false;
}

function previewMsgText(text) {
  const s = String(text || '');
  const lines = s.split('\n');
  let out = lines.length > LONG_MSG_LINES ? lines.slice(0, LONG_MSG_LINES).join('\n') : s;
  if (out.length > LONG_MSG_CHARS) out = out.slice(0, LONG_MSG_CHARS);
  return out + '\n\u2026';
}

function MsgCopyButton({ text }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(0);
  useEffect(() => () => { if (timerRef.current) clearTimeout(timerRef.current); }, []);
  if (!text) return null;
  const onCopy = () => {
    Promise.resolve(copyText(String(text || ''))).then((ok) => {
      if (!ok) { setCopied(false); return; }
      setCopied(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 1400);
    });
  };
  return html`<button type="button" class="ghost small msg-copy-btn"
    title=${PDC.t('gui.msg.copy_title', null, 'Copy message text')}
    onClick=${onCopy}>${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}</button>`;
}

// WP-9701 Slice 1B: a request blocked BEFORE any network dispatch (model
// policy refusal, spend cap/budget refusal, missing credential/API key, bad
// endpoint/config) renders as an error banner with honest zeroed telemetry
// and a direct Settings -> Model policy link -- never as an info
// "No files were changed." bubble. Python attaches `predispatch` fields; this
// text fallback classifies older/other emitters (mirror of pedacito/predispatch.py).
function isPreDispatchFailureMsg(m) {
  if (!m) return false;
  if (m.predispatch) return true;
  const t = String(m.text || '').trim();
  if (!t || t.length > 1200) return false;
  const low = t.toLowerCase();
  const markers = ['modelpolicyerror', 'model policy', 'does not match bound client endpoint',
    'unknown policy mode', 'strict cost cap', 'cost budget', 'token budget',
    'budget ceiling', 'budget refused', 'strict budget ceiling',
    'worst-case bound cannot be reserved', 'output token bound'];
  if (markers.some((k) => low.indexOf(k) !== -1)) return true;
  const credBefore = /\b(?:missing|no|invalid|unknown|expired|revoked|unconfigured|empty)\s+(?:(?:valid|configured|active)\s+)?(?:api[_ ]?key|credentials?|auth[_ ]?token|access[_ ]?token)\b/i;
  const credAfter = /\b(?:api[_ ]?key|credentials?|auth[_ ]?token|access[_ ]?token)\b(?:\s+(?:is|are|was|were|has|have|not|for\s+['"\w./:-]+)){0,4}\s+(?:missing|not\s+set|not\s+configured|required|invalid|unknown|not\s+found|expired|revoked)\b/i;
  return credBefore.test(low) || credAfter.test(low);
}

function PreDispatchNote(props) {
  const m = props.m || {};
  const tele = String(m.predispatch_telemetry || '')
    || PDC.t('wp9701.predispatch.telemetry', null,
      'Blocked before network dispatch \u00B7 0 calls \u00B7 $0.00');
  const hint = String(m.predispatch_hint || '')
    || PDC.t('wp9701.predispatch.hint', null,
      'Check the model policy, credentials and endpoint, then retry.');
  const openPolicy = () => {
    if (typeof PDC.openSettings === 'function') {
      PDC.openSettings({ tab: 'discovery', search: 'model_policy_mode' });
    }
  };
  return html`
    <div class="predispatch-note">
      <span class="tag err predispatch-pill" data-testid="predispatch-telemetry">${tele}</span>
      <span class="muted small-text predispatch-hint">${hint}</span>
      ${typeof PDC.openSettings === 'function' ? html`
        <button type="button" class="ghost small predispatch-settings-btn"
                data-testid="predispatch-settings-link"
                onClick=${openPolicy}>
          ${PDC.t('gui.error.predispatch_settings', null, 'Open Settings \u2192 Model policy')}
        </button>` : null}
    </div>`;
}

function MessageView(props) {             // pure router: hooks live in the leaves
  const m = props.m;
  if (m.role === 'user') return html`<${UserMsg} m=${m} />`;
  if (m.role === 'assistant') return html`<${AssistantMsg} m=${m} />`;
  if (m.role === 'stream' || m.role === 'activity') return html`<${FoldMsg} m=${m} />`;
  if (m.role === 'question') return html`<div class=${'msg question'}><${QuestionCard} m=${m} /></div>`;
  if (m.role === 'review') return html`<div class=${'msg review'}><${ReviewCard} m=${m} /></div>`;
  if (m.role === 'error') return html`<div class="msg error"><div class="bubble" data-error-banner="true">${m.text}<div class="msg-tools"><${MsgCopyButton} text=${m.text} /></div>${isPreDispatchFailureMsg(m) ? html`<${PreDispatchNote} m=${m} />` : null}</div></div>`;
  return html`<div class=${'msg ' + m.role + (m.kind ? ' ' + m.kind : '')}><${SystemMsg} m=${m} /></div>`;
}


function UserMsg(props) {
  const m = props.m;
  const [expanded, setExpanded] = useState(false);
  const long = useMemo(() => isLongMsgText(m.text), [m.text]);
  const display = long && !expanded ? previewMsgText(m.text) : (m.text || '');
  return html`
    <div class=${'msg user' + (m.kind === 'steer' ? ' steer' : '')}>
      <div class="bubble">
        <div class="msg-head-row">
          <div class="tag">${m.kind === 'steer' ? 'note to the model' : (m.mode || 'task')}</div>
          <div class="msg-tools">
            ${long ? html`<button type="button" class="ghost small msg-expand-btn"
              aria-expanded=${expanded ? 'true' : 'false'}
              onClick=${() => setExpanded(!expanded)}>${expanded
                ? PDC.t('gui.msg.collapse', null, 'Show less')
                : PDC.t('gui.msg.expand', null, 'Show full')}</button>` : null}
            <${MsgCopyButton} text=${m.text} />
          </div>
        </div>
        <div class="user-text">${display}</div>
        ${(m.attachments && m.attachments.length) ? html`
          <div class="chiprow">
            ${m.attachments.map((a, i) => a && a.kind === 'image' ? html`
              <span key=${i} class="fchip fchip-img">
                ${a.thumb ? html`<img class="attach-thumb" src=${a.thumb} alt=${a.name || 'image'} />` : '\uD83D\uDDBC\uFE0F'}
                <span>${a.name || 'image'}${a.width && a.height ? ' (' + a.width + '\u00D7' + a.height + ')' : ''}</span>
              </span>` : html`
              <span key=${i} class="fchip">\uD83D\uDCCE ${a.name} (${PDC.fmtInt(a.chars || 0)} chars)</span>`)}
          </div>` : null}
      </div>
    </div>`;
}


// Per-turn route badge (WP-8007). Old transcripts carry no route fields, so
// they render without a badge; the label is text, never color alone.
const ROUTE_BADGES = {
  ask: { glyph: '?', label: 'Read-only Q&A' },
  task: { glyph: '\u270E', label: 'Single-step Task' },
  auto: { glyph: '\u27F3', label: 'Multi-step Auto' },
  plan: { glyph: '\u2630', label: 'Plan' }
};
function RouteBadge(props) {
  const route = String(props.route || '').toLowerCase();
  const info = ROUTE_BADGES[route];
  if (!info) return null;
  const label = PDC.t('gui.route.' + route, null, info.label);
  return html`<span class=${'route-badge route-' + route} data-route=${route}
                     title=${PDC.t('gui.route.title', null, 'How pedacito handled this message')}>
    <span aria-hidden="true">${info.glyph}</span> ${label}</span>`;
}

function fmtDurationMs(ms) {
  const n = Number(ms || 0);
  if (!n || n < 0) return '';
  if (n < 1000) return Math.round(n) + 'ms';
  return (n / 1000).toFixed(1) + 's';
}

function ReasoningBlock({ text, ms, live }) {
  const raw = String(text || '');
  if (!raw) return null;
  const estTokens = Math.max(1, Math.round(raw.length / 4));
  const dur = fmtDurationMs(ms);
  const preRef = useRef(null);
  const stickRef = useRef(true);
  useEffect(() => {
    if (live && preRef.current && stickRef.current) preRef.current.scrollTop = preRef.current.scrollHeight;
  }, [live, raw.length]);
  return html`
    <details class=${'inline-reason' + (live ? ' live' : '')} open=${!!live}>
      <summary>
        <span class="ir-badge">${live ? PDC.t('gui.reason.live', null, 'Thinking\u2026') : PDC.t('gui.reason.label', null, 'Reasoning')}</span>
        <span class="muted small-text">
          ~${PDC.fmtInt(estTokens)} ${PDC.t('gui.reason.tokens', null, 'tok')} \u00B7 ${PDC.fmtInt(raw.length)} ${PDC.t('gui.reason.chars', null, 'chars')}${dur ? ' \u00B7 ' + dur : ''}
        </span>
      </summary>
      <pre class="ir-body" ref=${preRef} onScroll=${(e) => {
        const el = e.currentTarget;
        stickRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
      }}>${raw}</pre>
    </details>`;
}

function ToolTimelineCard({ item }) {
  const [copied, setCopied] = useState(false);
  const st = String(item.status || (item.ok === false ? 'error' : item.ok === true ? 'ok' : 'running'));
  const dur = fmtDurationMs(item.duration_ms);
  // R1-NEW-03: render the persisted observation text (gather emits `preview`,
  // core normalizes it to `output_preview`). Older/raw rows may still carry
  // `preview`/`error`, so accept both instead of a silent collapsed "✗ error".
  const outText = String(item.output_preview || item.preview || item.error || '');
  const chars = Number(item.chars || item.obs_chars || 0);
  const hasOut = !!(outText || item.exit_code != null || chars > 0);
  const onCopy = (e) => {
    e.stopPropagation();
    const text = [item.tool, item.args_preview, outText].filter(Boolean).join('\n');
    Promise.resolve(copyText(text)).then((ok) => {
      if (!ok) { setCopied(false); return; }
      setCopied(true);
      setTimeout(() => setCopied(false), 1300);
    });
  };
  return html`
    <details class=${'inline-tool-card st-' + st}>
      <summary>
        <span class="itc-tool">${item.tool || 'tool'}</span>
        ${item.args_preview ? html`<span class="itc-args ellip">${item.args_preview}</span>` : null}
        <span class="grow"></span>
        ${dur ? html`<span class="muted small-text">${dur}</span>` : null}
        ${item.exit_code != null ? html`<span class="itc-exit">exit ${item.exit_code}</span>` : null}
        <span class=${'itc-pill st-' + st}>${st === 'running' ? '\u2026' : st === 'error' ? '\u2717 error' : '\u2713 ok'}</span>
        ${hasOut ? html`<button type="button" class="ghost small itc-copy"
          title=${PDC.t('gui.tool.copy', null, 'Copy tool output')}
          onClick=${onCopy}>${copied ? '\u2713' : PDC.t('gui.msg.copy', null, 'Copy')}</button>` : null}
      </summary>
      ${outText ? html`<pre class="itc-out">${outText}</pre>`
        : (item.exit_code != null ? html`<pre class="itc-out">exit ${item.exit_code}</pre>`
        : (chars > 0 ? html`<div class="muted small-text itc-empty">${PDC.lang === 'es' ? '(' + PDC.fmtInt(chars) + ' caracteres observados)' : '(' + PDC.fmtInt(chars) + ' chars observed)'}</div>`
        : (st === 'running' ? html`<div class="muted small-text itc-empty">${PDC.t('gui.tool.running', null, 'Running\u2026')}</div>` : null)))}
    </details>`;
}

// WP-91102A Slice 2B-2 (Calm Workspace): the tool timeline is collapsed by
// default into one compact expandable group. Failing tool cards always stay
// surfaced outside the collapsed body so their error text is readable without
// expanding. Open/closed state is component-local (never persisted).
function _toolItemState(item) {
  return String((item && item.status)
    || (item && item.ok === false ? 'error' : item && item.ok === true ? 'ok' : 'running'));
}

function _toolItemFailed(item) {
  return !!(item && (_toolItemState(item) === 'error' || item.ok === false));
}

function ToolTimelineList({ items }) {
  const list = Array.isArray(items) ? items : [];
  const [open, setOpen] = useState(false);
  if (!list.length) return null;
  const running = list.some((item) => _toolItemState(item) === 'running');
  const failedItems = list.filter(_toolItemFailed);
  const bodyItems = list.filter((item) => !_toolItemFailed(item));
  const toggleTip = PDC.t('gui.tools.group_toggle', null, 'Show or hide the individual tool calls');
  const label = running
    ? PDC.t('gui.tools.group_running', { n: list.length }, 'Running tools (' + list.length + ')\u2026')
    : PDC.t('gui.tools.group_done', { n: list.length }, 'Ran ' + list.length + ' tools');
  return html`
    <div class="inline-tool-list" role="region" aria-label=${PDC.t('gui.tool.timeline', null, 'Tool calls')}>
      <div class="inline-tool-group" data-tool-group=${open ? 'open' : 'collapsed'} data-tool-count=${list.length}>
        <button type="button" class="inline-tool-group-head" aria-expanded=${open ? 'true' : 'false'}
          title=${toggleTip} aria-label=${toggleTip} onClick=${() => setOpen(!open)}>
          <span class="inline-tool-group-chevron" aria-hidden="true">\u25B8</span>
          <span class="inline-tool-group-label">${label}</span>
          ${failedItems.length ? html`<span class="inline-tool-group-fail">${
            PDC.t('gui.tools.group_failed', { n: failedItems.length }, failedItems.length + ' failed')}</span>` : null}
        </button>
        ${failedItems.length ? html`
          <div class="inline-tool-group-errors">
            ${failedItems.map((item, idx) => html`<${ToolTimelineCard} key=${item.id || ('fail-' + idx)} item=${item} />`)}
          </div>` : null}
        <div class="inline-tool-group-body" hidden=${!open}>
          ${bodyItems.map((item, idx) => html`<${ToolTimelineCard} key=${item.id || idx} item=${item} />`)}
        </div>
      </div>
    </div>`;
}

function _foldLiveSubagentSse(kind, ev) {
  if (!ev || typeof ev !== 'object') return;
  if (!S.ui.liveSubagentEvents || typeof S.ui.liveSubagentEvents !== 'object') {
    S.ui.liveSubagentEvents = {};
  }
  const map = S.ui.liveSubagentEvents;
  if (kind === 'subagent_swap') {
    S.ui.lastSubagentSwap = { ...ev };
    const cid = String(ev.child_id || ev.session_id || '').trim();
    if (cid && map[cid]) {
      map[cid] = { ...map[cid], swap: { ...ev } };
    }
    emit();
    return;
  }
  const cid = String(ev.child_id || ev.session_id || '').trim();
  if (!cid) return;
  const prev = map[cid] || { child_id: cid, session_id: cid, steps: [], files_touched: [], checks: [] };
  const next = { ...prev, ...ev, child_id: cid, session_id: cid };
  // WP-91103A Slice 4B: terminal subagent statuses are exactly
  // done | failed | interrupted | cancelled; anything else stays non-running
  // and can never carry a stale Cancel action or a running badge.
  if (String(next.status || '').toLowerCase() === 'canceled') next.status = 'cancelled';
  if (kind === 'subagent_start') {
    // A retry only becomes live again when the daemon confirms a fresh start.
    if (S.ui.subagentRetrying) delete S.ui.subagentRetrying[cid];
    if (S.ui.subagentCancelReq) delete S.ui.subagentCancelReq[cid];
    if (next.retry_pending) delete next.retry_pending;
    next.cancel_requested = false;
    next.status = String(ev.status || 'running');
    // WP-91103B Defect 4: a start that opens a NEW run (new run_id, or the
    // previous card was already terminal) must drop the old run's terminal
    // residue -- stale [cancelled]/error text, an old digest, old steps or
    // conflict/swap debris must never show on an actively running card.
    const prevTerminal = SUBAGENT_TERMINAL.indexOf(
      String(prev.status || '').toLowerCase()) >= 0;
    const freshRun = !!(ev.run_id && prev.run_id && ev.run_id !== prev.run_id)
      || (ev.run_id && !prev.run_id) || prevTerminal;
    if (freshRun) {
      next.error = '';
      next.digest_preview = '';
      next.steps = [];
      delete next.conflict;
      delete next.swap;
      next.files_touched = [];
      next.checks = [];
      next.tokens_in = 0;
      next.tokens_out = 0;
      next.tokens = 0;
      next.cost_usd = 0;
      next.turns = 0;
      next.duration_s = 0;
      next.activity = '';
      next.ok = null;
      next.worktree_branch = String(ev.worktree_branch || ev.branch || '');
    } else {
      // Even an ordinary restart never carries the old terminal text.
      next.error = '';
      next.digest_preview = '';
    }
    if (!Number(next.started_at || next.started_ts || 0) || freshRun) {
      next.started_at = Number(ev.started_at || 0) || (Date.now() / 1000);
    }
    next.updated_at = Number(ev.updated_at || 0) || (Date.now() / 1000);
  } else if (kind === 'subagent_step') {
    const steps = Array.isArray(prev.steps) ? prev.steps.slice(-39) : [];
    steps.push({
      step_index: ev.step_index || (steps.length + 1),
      action: ev.action || 'step',
      summary: ev.summary || '',
      status: ev.status || 'running',
      tokens_in: ev.tokens_in || 0,
      tokens_out: ev.tokens_out || 0,
      cost_usd: ev.cost_usd || 0,
    });
    next.steps = steps;
    if (ev.status) next.status = ev.status;
    if (ev.cost_usd != null) next.cost_usd = Math.max(Number(prev.cost_usd || 0), Number(ev.cost_usd || 0));
    if (!Number(next.started_at || next.started_ts || 0)) {
      next.started_at = Date.now() / 1000;   // elapsed ticks from first sight
    }
    next.updated_at = Number(ev.updated_at || 0) || (Date.now() / 1000);
  } else if (kind === 'subagent_conflict') {
    next.conflict = { ...ev };
    next.status = 'review';
    const curFiles = Array.isArray(prev.files_touched) ? prev.files_touched.slice() : [];
    (ev.paths || []).forEach((p) => { if (p && curFiles.indexOf(p) < 0) curFiles.push(p); });
    next.files_touched = curFiles;
  } else if (kind === 'subagent_finished') {
    next.status = String(ev.status || (ev.ok === false ? 'failed' : 'done'));
    if (next.status === 'canceled' || next.status === 'stopped') next.status = 'cancelled';
    else if (next.status !== 'done' && next.status !== 'failed'
             && next.status !== 'interrupted' && next.status !== 'cancelled') {
      next.status = ev.ok === false ? 'failed' : 'done';
    }
    if (S.ui.subagentRetrying) delete S.ui.subagentRetrying[cid];
    if (S.ui.subagentCancelReq) delete S.ui.subagentCancelReq[cid];
    delete next.retry_pending;
    next.cancel_requested = false;
    next.updated_at = Number(ev.updated_at || 0) || (Date.now() / 1000);
  }
  map[cid] = next;
  // Terminal subagent SSE: refresh the live-agents cache so a stale
  // pre-finish poll row cannot resurrect a running badge on the next merge.
  if (kind === 'subagent_finished' || kind === 'subagent_conflict') refreshLiveAgents();
  emit();
}

// WP-91103A Slice 4B: the parent chat run is live only while its job is
// running and no terminal status has settled. After the parent ends, every
// surviving child card must read terminal (done/failed/interrupted/cancelled)
// and drop its Cancel action.
function parentJobLive() {
  const j = job();
  if (!j || j.cancelled) return false;
  const s = S.status || {};
  if (s.terminal_status) return false;
  if (RT.lastEndedJob) return false;
  return true;
}

function SubagentTree({ items, liveAgents, parentLive: parentLiveProp }) {
  const es = PDC.lang === 'es';
  const jobSubs = Array.isArray(items) ? items : [];
  const sseMap = (S.ui && S.ui.liveSubagentEvents) || {};
  const bgRows = Array.isArray(liveAgents) ? liveAgents : [];
  const parentLive = (parentLiveProp === undefined) ? parentJobLive() : !!parentLiveProp;
  const childRows = [];
  const byId = Object.create(null);
  const mergeChild = (raw) => {
    if (!raw || typeof raw !== 'object') return;
    const cid = String(raw.child_id || raw.session_id || '');
    if (!cid) { childRows.push(raw); return; }
    if (!byId[cid]) {
      byId[cid] = { ...raw, child_id: cid, session_id: cid };
      childRows.push(byId[cid]);
    } else {
      Object.assign(byId[cid], raw);
    }
  };
  // Merge precedence: parent-owned truth wins. `S.liveAgents` may hold a stale
  // pre-finish poll row (it is not refreshed on every subagent SSE), so merge
  // it FIRST; `job.subagents` and the SSE events override it last.
  const bgDaemons = [];
  bgRows.forEach((ag) => {
    if (ag && (ag.kind === 'subagent' || ag.child_id)) mergeChild(ag);
    else if (ag) bgDaemons.push(ag);
  });
  jobSubs.forEach(mergeChild);
  Object.keys(sseMap).forEach((k) => mergeChild(sseMap[k]));
  const swapInfo = S.ui && S.ui.lastSubagentSwap;
  // WP-91103A Slice 4B / Invariant #7: the tree panel only appears when there
  // is real content -- ordinary single-agent turns render nothing here.
  if (!childRows.length && !bgDaemons.length && !swapInfo) return null;

  // Effective status: retries read as queued (never running until
  // subagent_start) and a ended parent forces every surviving card terminal.
  const effStatus = (sub) => {
    let st = String((sub && (sub.status || sub.state)) || 'running').toLowerCase();
    if (st === 'canceled') st = 'cancelled';
    const cid = String((sub && (sub.child_id || sub.session_id)) || '');
    if (S.ui.subagentRetrying && S.ui.subagentRetrying[cid]) st = 'queued';
    if (!parentLive && SUBAGENT_TERMINAL.indexOf(st) < 0 && st !== 'review') st = 'interrupted';
    return st;
  };
  // A retrying card is not live yet: no running badge and no Cancel until the
  // daemon confirms the fresh subagent_start.
  const isActiveChild = (sub) => {
    const cid = String((sub && (sub.child_id || sub.session_id)) || '');
    if (S.ui.subagentRetrying && S.ui.subagentRetrying[cid]) return false;
    return CHILD_ACTIVE.indexOf(effStatus(sub)) >= 0;
  };
  const hasActiveChild = childRows.some(isActiveChild);
  const cancelDaemon = (sid) => {
    PDC.api('/api/agents/' + encodeURIComponent(sid) + '/cancel', {}).then((j) => {
      if (j && j.ok) PDC.toast(PDC.t('gui.agents.cancelled', null, 'Cancel requested.'));
      else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true);
      refreshLiveAgents();
      refreshState();
    });
  };
  const cancelAll = () => {
    PDC.api('/api/agents/cancel-all', {}).then((j) => {
      if (j && j.ok) PDC.toast(es ? 'Hijos activos cancelados.' : 'Active children cancelled.');
      else PDC.toast((j && j.detail) || (es ? 'No se pudo cancelar.' : 'Could not cancel children.'), true);
      refreshLiveAgents();
      refreshState();
    });
  };
  // WP-91104: conflict/diff preview — fetch the recoverable patch the
  // delegation backend staged and render it inline. A refused read (outside
  // the workspace, sensitive path) degrades to the path text, never an error
  // modal, and never auto-applies anything.
  const previewConflictPatch = (cid, patchPath) => {
    if (!patchPath) return;
    const card = document.querySelector('[data-conflict-preview="' + cid + '"]');
    if (!card) return;
    const existing = card.querySelector('.conflict-patch-diff');
    if (existing) { existing.remove(); return; }
    PDC.api('/api/file?path=' + encodeURIComponent(patchPath), null, 'GET')
      .then((j) => {
        const pre = document.createElement('pre');
        pre.className = 'conflict-patch-diff mono small-text';
        pre.style.cssText = 'flex-basis:100%;margin:4px 0 0 0;max-height:220px;'
          + 'overflow:auto;background:var(--bg,transparent);white-space:pre-wrap';
        pre.textContent = (j && j.text) ? j.text
          : String((j && j.detail) || (es ? 'Parche no disponible: ' : 'Patch not available: ') + patchPath);
        card.appendChild(pre);
      })
      .catch(() => {
        PDC.toast(es ? 'No se pudo leer el parche.' : 'Could not read the patch.', true);
      });
  };
  return html`
    <div class="inline-subagent-tree" role="region" aria-label=${PDC.t('gui.subagent.tree', null, 'Subagents & Background Jobs')}>
      <div class="ist-head">
        <b>${PDC.t('gui.subagent.tree', null, 'Subagents & Background Jobs')}</b>
        <span class="muted small-text grow">(${childRows.length + bgDaemons.length})</span>
        ${hasActiveChild ? html`<button type="button" class="small danger" onClick=${cancelAll}>${es ? 'Cancelar todos' : 'Cancel all'}</button>` : null}
        <button type="button" class="ghost small" onClick=${() => agentsDialog()}>${PDC.t('gui.agents.inspect', null, 'Inspect')}</button>
      </div>
      ${swapInfo ? html`<div class="muted small-text" style="margin-bottom:4px">
        ${(es ? 'Cambio GPU: ' : 'GPU swap: ') + (swapInfo.from_state || '?') + ' \u2192 ' + (swapInfo.to_state || '?')
          + (swapInfo.loaded_model ? ' (' + swapInfo.loaded_model + ')' : '')}
      </div>` : null}
      <div class="ist-list">
        ${childRows.map((sub, i) => {
          const cid = sub.child_id || sub.session_id || ('sub-' + i);
          const conflictSlot = sub.conflict ? html`
            <div class="note-box err small-text" data-conflict-preview=${cid}>
              <b>${PDC.t('conflict.preview_title', null,
                'Conflict preview (needs your decision before merge)')}</b>
              <div>
                ${(es ? 'Conflicto: ' : 'Conflict: ') + (sub.conflict.conflict_kind || '')}
                ${sub.conflict.worktree_branch ? ' · ' + (es ? 'rama: ' : 'branch: ') + sub.conflict.worktree_branch : ''}
              </div>
              ${(sub.conflict.paths || []).length ? html`<div class="mono">${(es ? 'Archivos: ' : 'Files: ')
                + sub.conflict.paths.join(', ')}</div>` : null}
              <div>${PDC.t('conflict.preview_body', { files: String((sub.conflict.paths || []).length) },
                ((sub.conflict.paths || []).length) + ' files conflict; review the recoverable patch before applying it.'
                + (sub.conflict.resolution_hint ? ' Hint: ' + sub.conflict.resolution_hint : ''))}</div>
              ${sub.conflict.recoverable_patch_path ? html`<button type="button" class="ghost small"
                onClick=${() => previewConflictPatch(cid, sub.conflict.recoverable_patch_path)}>
                ${es ? 'Ver parche' : 'Preview patch'}</button>` : null}
            </div>` : null;
          return html`<div key=${'sub:' + cid} class="ist-node ist-node-card"
              data-child-id=${cid} data-status=${effStatus(sub)}>
            <${SubagentCard} sub=${sub} scope="chat" conflictSlot=${conflictSlot} />
          </div>`;
        })}
        ${bgDaemons.map((ag) => {
          const st = ag.state || 'idle';
          const active = AGENT_ACTIVE.indexOf(st) >= 0;
          return html`<div key=${'ag:' + ag.session_id} class=${'ist-node st-' + st}>
            <span class="ist-branch" aria-hidden="true">\u251C\u2500</span>
            <span class="tag">${ag.background ? 'bg' : 'daemon'}</span>
            <span class="small-text ellip grow">${ag.task || ag.session_id}</span>
            <span class=${'itc-pill st-' + (st === 'running' ? 'running' : st === 'failed' ? 'error' : 'ok')}>${st}</span>
            <button type="button" class="ghost small" onClick=${() => agentsDialog()}>${PDC.t('gui.agents.inspect', null, 'Inspect')}</button>
            ${active ? html`<button type="button" class="small danger" onClick=${() => cancelDaemon(ag.session_id)}>${PDC.t('gui.agents.cancel', null, 'Cancel')}</button>` : null}
          </div>`;
        })}
      </div>
    </div>`;
}

// WP-9902 Part A: live running token/USD usage inside the running turn card.
// Shares the defensive reader with the footer strip so both stay in sync and
// CDP dogfood can assert mid-run updates via the data-live-* hooks.
function LiveUsageLine() {
  const lt = liveTelemetryOf();
  if (!lt.running || !lt.hasData) return null;
  return html`
    <div class="live-usage-line" id="liveUsageLine" data-live-usage="1"
         data-live-running="true"
         title=${PDC.t('gui.tele.live_title', null, 'Live tokens and USD spend for the running execution')}>
      <span class="live-usage-chip live-usage-tokens" data-live-tokens=${lt.total}>
        ${PDC.t('gui.tele.live', null, 'LIVE')} \u00B7 ${liveTokenText(lt)}
      </span>
      <span class="live-usage-chip live-usage-cost" data-live-cost=${lt.shownInclusive.toFixed(4)}>
        ${liveCostText(lt)}
      </span>
      ${lt.hasCap ? html`
        <span class="live-usage-chip live-usage-headroom"
              data-live-headroom=${lt.remaining.toFixed(4)}>
          $${lt.remaining.toFixed(4)} ${PDC.t('gui.tele.live_headroom', null, 'cap left')}</span>` : null}
      ${(lt.turnIn || lt.turnOut || lt.turnCost) ? html`
        <span class="live-usage-chip live-usage-turn" data-live-turn="1">
          ${PDC.t('gui.tele.live_turn', null, 'turn')}
          ${PDC.fmtTokens(lt.turnIn)} ${PDC.t('gui.tele.live_in', null, 'in')} /
          ${PDC.fmtTokens(lt.turnOut)} ${PDC.t('gui.tele.live_out', null, 'out')}${lt.turnCost
            ? ' \u00B7 $' + lt.turnCost.toFixed(4) : ''}
        </span>` : null}
    </div>`;
}

function LiveInlineActivity() {
  const rawJob = job();
  const j = isInternalBootJob(rawJob) ? null : rawJob;   // WP-91101: boot jobs are not chat runs
  const liveAgents = S.liveAgents || [];
  useEffect(() => {
    const es = RT.es;
    if (!es || typeof es.addEventListener !== 'function') return undefined;
    const kinds = ['subagent_start', 'subagent_step', 'subagent_finished', 'subagent_swap', 'subagent_conflict'];
    const handlers = kinds.map((kind) => {
      const fn = (e) => {
        try { _foldLiveSubagentSse(kind, JSON.parse(e.data)); } catch (err) {}
      };
      es.addEventListener(kind, fn);
      return [kind, fn];
    });
    return () => {
      handlers.forEach(([kind, fn]) => {
        try { es.removeEventListener(kind, fn); } catch (err) {}
      });
    };
  }, [RT.es]);
  const hasSseSubs = !!(S.ui && S.ui.liveSubagentEvents && Object.keys(S.ui.liveSubagentEvents).length);
  // WP-91103A Slice 4B: the parent chat run is live while its job runs and no
  // terminal status has settled; boot jobs are never chat runs (WP-91101).
  const parentLive = !!(j && !j.cancelled
    && !(S.status && S.status.terminal_status) && !RT.lastEndedJob);
  if (!j && !liveAgents.length && !hasSseSubs) return null;
  const rText = (j && (j.reasoning_text || j.live_reasoning)) || '';
  const rMs = (j && j.reasoning_ms) || 0;
  const tl = (j && j.tool_timeline) || [];
  const subs = (j && j.subagents) || [];
  if (!rText && !tl.length && !subs.length && !liveAgents.length && !hasSseSubs && !parentLive) {
    return null;
  }
  return html`
    <div class="msg assistant live-inline-card" id="liveInlineCard" aria-live="off" aria-busy="true">
      <div class="bubble">
        <${LiveUsageLine} />
        <${ReasoningBlock} text=${rText} ms=${rMs} live=${!!(j && j.stream_phase === 'reasoning')} />
        <${ToolTimelineList} items=${tl} />
        <${SubagentTree} items=${subs} liveAgents=${liveAgents} parentLive=${parentLive} />
      </div>
    </div>`;
}

const TOOL_PROTOCOL_ACTIONS = new Set([
  'read', 'write', 'edit', 'edit_file', 'write_file', 'delete', 'delete_file',
  'move', 'rename', 'run', 'shell', 'command', 'bash', 'grep', 'glob', 'find',
  'list', 'search', 'fetch', 'finish', 'done', 'ask', 'question', 'patch',
  'create', 'remove', 'inspect', 'verify', 'test', 'tests',
]);

function isToolProtocolObj(obj) {
  if (Array.isArray(obj)) return obj.length > 0 && obj.every(isToolProtocolObj);
  if (!obj || typeof obj !== 'object') return false;
  if (Array.isArray(obj.tool_calls)) return true;
  if (typeof (obj.tool || obj.tool_name) === 'string' && (obj.tool || obj.tool_name).trim()) return true;
  if (typeof obj.action === 'string' && obj.action.trim()) {
    const act = obj.action.trim().toLowerCase();
    if (TOOL_PROTOCOL_ACTIONS.has(act)) return true;
    for (const k of ['file', 'path', 'rel', 'command', 'cmd', 'args', 'arguments', 'pattern', 'query', 'summary', 'text', 'content', 'target']) {
      if (Object.prototype.hasOwnProperty.call(obj, k)) return true;
    }
  }
  if (typeof obj.name === 'string' && obj.name.trim()
      && ('arguments' in obj || 'parameters' in obj || 'args' in obj)) return true;
  if (obj.function && typeof obj.function === 'object' && 'name' in obj.function) return true;
  return false;
}

function stripToolProtocolJson(text) {
  let s = String(text || '');
  if (!s) return '';
  s = s.replace(/<tool_call\b[^>]*>[\s\S]*?<\/tool_call>/gi, '');
  let out = '';
  let i = 0;
  while (i < s.length) {
    if (s.startsWith('```', i)) {
      const nl = s.indexOf('\n', i + 3);
      if (nl !== -1) {
        const lang = s.slice(i + 3, nl).trim().toLowerCase();
        if (lang === '' || lang === 'json' || lang === 'tool' || lang === 'tool_call') {
          const close = s.indexOf('\n```', nl);
          if (close !== -1) {
            const inner = s.slice(nl + 1, close).trim();
            if (inner.startsWith('{') || inner.startsWith('[')) {
              try {
                if (isToolProtocolObj(JSON.parse(inner))) {
                  i = close + 4;
                  while (i < s.length && (s[i] === ' ' || s[i] === '\t' || s[i] === '\r' || s[i] === '\n')) i += 1;
                  continue;
                }
              } catch (e) {}
            }
          }
        }
      }
    }
    if (s[i] === '{') {
      const head = s.slice(i, i + 80);
      if (/^\{\s*"(?:tool_calls|tool|tool_name|action|name|arguments|parameters|args|function)"\s*:/.test(head)) {
        let depth = 0, inStr = false, esc = false, end = -1;
        for (let j = i; j < s.length; j += 1) {
          const ch = s[j];
          if (inStr) {
            if (esc) esc = false;
            else if (ch === '\\') esc = true;
            else if (ch === '"') inStr = false;
          } else {
            if (ch === '"') inStr = true;
            else if (ch === '{') depth += 1;
            else if (ch === '}' && --depth === 0) { end = j + 1; break; }
          }
        }
        if (end > i) {
          try {
            if (isToolProtocolObj(JSON.parse(s.slice(i, end)))) {
              i = end;
              while (i < s.length && (s[i] === ' ' || s[i] === '\t' || s[i] === '\r' || s[i] === '\n')) i += 1;
              continue;
            }
          } catch (e) {}
        }
      }
    }
    out += s[i];
    i += 1;
  }
  return out.replace(/\n{3,}/g, '\n\n').trim();
}

function budgetModeLabel(mode, cap) {
  const capText = String(Number(cap || 0));
  if (mode === 'strict') {
    return PDC.t('cli.budget.label.strict', { cap: capText },
      'Budget mode: strict ceiling (hard cap $' + capText + '; reserved before each call)');
  }
  if (mode === 'advisory') {
    return PDC.t('cli.budget.label.advisory', { cap: capText },
      'Budget mode: advisory estimate (soft cap $' + capText + '; legacy estimate-only \u2014 pass --strict-cost for a hard ceiling)');
  }
  return PDC.t('cli.budget.label.uncapped', null,
    'Budget mode: uncapped (no cost limit configured)');
}

function BudgetSummary(props) {
  const m = props.m || {};
  const s = props.s || {};
  const mode = String(m.budget_mode || m.stats && m.stats.budget_mode || '').trim();
  const receipt = String(m.receipt_path || m.stats && m.stats.receipt_path
    || (mode ? (s.last_receipt_path || '') : '') || '');
  if (!mode && !receipt) return null;
  const cap = Number(m.budget_cap_usd != null ? m.budget_cap_usd
    : (m.stats && m.stats.budget_cap_usd != null ? m.stats.budget_cap_usd : 0));
  const tone = mode === 'strict' ? 'strict' : (mode === 'advisory' ? 'advisory' : 'uncapped');
  return html`
    <div class=${'budget-summary budget-' + tone} data-budget-mode=${mode || 'uncapped'}>
      ${mode ? html`<span class=${'tag budget-label ' + tone}>${budgetModeLabel(mode, cap)}</span>` : null}
      ${receipt ? html`<span class="muted small-text budget-receipt">${PDC.t('cli.budget.receipt', { path: receipt }, 'Cost receipt: ' + receipt)}</span>` : null}
    </div>`;
}

function AssistantMsg(props) {
  const m = props.m;
  const visibleText = useMemo(() => stripToolProtocolJson(m.text), [m.text, m.rev]);
  const parsed = useMemo(() => md(visibleText), [visibleText]);
  const [expanded, setExpanded] = useState(false);
  const long = useMemo(() => isLongMsgText(visibleText), [visibleText]);
  const s = S.status || {};
  const handoffSid = m.session_store_id || s.active_thread_store_id || '';
  const showHandoff = !!(handoffSid && visibleText && (
    m.kind === 'explain' || m.resolved_route === 'ask' || !s.root
  ));
  const stats = m.stats || {};
  const usageEvidence = stats.usage_evidence || null;
  const usageQuery = (usageEvidence?.identity?.query) || {};
  const usageReportScope = String(usageQuery.scope || '').toLowerCase();
  const usageScope = usageReportScope === 'tree' ? 'tree' : 'session';
  const usageRoot = usageScope === 'tree'
    ? String(stats.usage_root_task_id || usageQuery.root_task_id || '') : '';
  const costDisplay = stats.cost_display || 'unknown';
  return html`
    <div class=${'msg assistant' + (m.kind ? ' ' + m.kind : '')}>
      <div class="bubble">
        <div class="msg-head-row">
          ${m.resolved_route ? html`<div class="route-row"><${RouteBadge} route=${m.resolved_route} /></div>` : html`<span></span>`}
          <div class="msg-tools">
            ${long ? html`<button type="button" class="ghost small msg-expand-btn"
              aria-expanded=${expanded ? 'true' : 'false'}
              onClick=${() => setExpanded(!expanded)}>${expanded
                ? PDC.t('gui.msg.collapse', null, 'Show less')
                : PDC.t('gui.msg.expand', null, 'Show full')}</button>` : null}
            <${MsgCopyButton} text=${visibleText} />
          </div>
        </div>
        ${m.reasoning_text ? html`<${ReasoningBlock} text=${m.reasoning_text} ms=${m.reasoning_ms} live=${false} />` : null}
        ${(m.tool_timeline && m.tool_timeline.length) ? html`<${ToolTimelineList} items=${m.tool_timeline} />` : null}
        ${(m.subagents && m.subagents.length) ? html`<${SubagentTree} items=${m.subagents} liveAgents=${[]} />` : null}
        ${m.head ? html`<div class=${'head ' + (m.level || '')}>${m.head}</div>` : null}
        ${visibleText ? html`<div class=${'md' + (long && !expanded ? ' msg-collapsed' : '')}>${parsed}</div>` : null}
        ${(m.results && m.results.length) ? html`
          <ul class="results">
            ${m.results.map((x, i) => html`
              <li key=${i} class=${x.ok ? (/^not written/.test(x.message || '') ? 'skip' : 'ok') : 'no'}>
                ${x.file + ' \u2014 ' + x.message}</li>`)}
          </ul>` : null}
        ${m.kind === 'plan_ready' ? html`
          <div class="row">
            <button class="small" onClick=${() => setView('right')}>Open plan</button>
            <button class="small primary" onClick=${() => PDC.runPlan()}>Implement it now</button>
          </div>` : null}
        ${showHandoff ? HandoffButtons(handoffSid) : null}
        ${(m.stats && (m.stats.calls || m.stats.usage_evidence || m.stats.cost_display)) ? html`
          <div class="footer">${Number(m.stats.calls || 0) + ' calls \u00B7 ' + PDC.fmtTokens(m.stats.tokens_in) + ' in / ' + PDC.fmtTokens(m.stats.tokens_out) + ' out'
            + ' \u00B7 ' + costDisplay
            + (m.stats.seconds ? ' \u00B7 ' + Math.round(m.stats.seconds) + 's' : '')}</div>` : null}
        <${BudgetSummary} m=${m} s=${s} />
        ${usageEvidence ? html`<${UsageEvidence} report=${usageEvidence} compact=${true}
          sessionId=${stats.usage_session_id || handoffSid}
          scope=${usageScope} rootTaskId=${usageRoot} />` : null}
      </div>
    </div>`;
}


function FoldMsg(props) {                 // stream / activity transcripts
  const m = props.m;
  const preRef = useRef(null);
  const scrollRafRef = useRef(0);
  const stickRef = useRef(true);
  if (m.uiOpen === undefined) m.uiOpen = jobActive(m.job) && !isInternalBootJob(job());
  const open = m.uiOpen;
  useEffect(() => {
    stickRef.current = true;
  }, [m.id]);
  useEffect(() => {
    if (!open || scrollRafRef.current || !stickRef.current) return;
    scrollRafRef.current = requestAnimationFrame(() => {
      scrollRafRef.current = 0;
      const el = preRef.current;
      if (el && stickRef.current) el.scrollTop = el.scrollHeight;
    });
  }, [m.rev, open]);
  useEffect(() => () => {
    if (scrollRafRef.current) cancelAnimationFrame(scrollRafRef.current);
    scrollRafRef.current = 0;
  }, []);
  const shownText = useMemo(
    () => (m.role === 'stream' ? stripToolProtocolJson(m.text) : (m.text || '')),
    [m.role, m.text, m.rev]
  );
  const lineCount = useMemo(() => (shownText ? shownText.split('\n').length : 0), [shownText]);
  const summary = m.role === 'stream'
    ? 'Model output \u00B7 ' + (m.site || 'answer')
    : 'Lookups \u00B7 ' + lineCount;
  if (m.role === 'stream' && !shownText) return null;
  return html`
    <div class=${'msg ' + m.role} aria-live="off" aria-busy=${(jobActive(m.job) && !isInternalBootJob(job())) ? 'true' : null}>
      <details class=${m.role} open=${open} ontoggle=${(e) => { m.uiOpen = e.target.open; }}>
        <summary>${summary}</summary>
        <pre ref=${preRef} onScroll=${(e) => {
          const el = e.currentTarget;
          stickRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
        }}>${shownText}</pre>
      </details>
    </div>`;
}


function SystemMsg(props) {
  const m = props.m;
  const j = job();
  if (m.kind === 'handoff') {
    return html`<div class="md">${md(m.text)}</div><div class="msg-tools"><${MsgCopyButton} text=${m.text} /></div>`;
  }
  return html`
    <div class="sys-msg-row">
      <span class="grow">${m.text}</span>
      <${MsgCopyButton} text=${m.text} />
    </div>
    <${BudgetSummary} m=${m} s=${S.status || {}} />
    ${m.kind === 'opened' && m.needs_index && !S.status.has_index ? html`
      <div class="row" style="justify-content:center;margin-top:6px">
        <button class="small primary" disabled=${!!j} onClick=${() => buildIndex(false)}>${PDC.t('gui.menu.quick_index', null, 'Quick index (no summaries)')}</button>
        <button class="small" disabled=${!!j} onClick=${() => confirmAiSummaries()}>${PDC.t('gui.composer.ai_summaries', null, 'AI summaries\u2026')}</button>
      </div>` : null}`;
}


// WP-9004 (E-04): AI summaries are an explicit opt-in. Before spending one
// model call per eligible unit + per file, show the count/cost preview and
// ask for confirmation; the primary buttons build the structural index only.
function confirmAiSummaries() {
  const s = S.status || {};
  const files = Number(s.index_files || 0);
  const units = Number(s.index_chunks || 0);
  const msg = (files > 0 || units > 0)
    ? PDC.t('gui.composer.ai_summaries_confirm',
        { units: units, files: files, calls: units + files },
        'Generate AI summaries for about {units} units across {files} files?\n\nThis costs up to about {calls} model calls (cached summaries are reused) and can take a while on a local model. The quick index alone is enough to start working.')
    : PDC.t('gui.composer.ai_summaries_confirm_unknown', null,
        'Generate AI summaries while building the index?\n\nThis costs one model call per eligible unit and per file, so it can take a while and spend tokens. The quick index alone is enough to start working.');
  PDC.confirm(msg, PDC.t('gui.composer.ai_summaries_ok', null, 'Build with summaries'))
    .then((ok) => { if (ok) buildIndex(true); });
}


function QuestionCard(props) {
  const m = props.m;
  const inpRef = useRef(null);
  useEffect(() => { if (!m.answered && inpRef.current) inpRef.current.focus(); }, [m.answered]);
  const answer = (t) => PDC.api('/api/answer', { qid: m.qid, text: t }).then(refreshState);
  return html`
    <div class=${'card' + (m.answered ? ' done' : '')}>
      <div class="title">The model asks</div>
      <div style="white-space:pre-wrap">${m.text}</div>
      ${m.answered
        ? html`<div class="muted small-text" style="margin-top:4px">
            ${m.answer ? 'Your answer: ' + m.answer : 'No answer \u2014 the model chose.'}</div>`
        : html`<div class="row">
            <input type="text" class="grow" ref=${inpRef} placeholder="your answer\u2026"
                   onkeydown=${(e) => { if (e.key === 'Enter') answer(inpRef.current.value); }} />
            <button class="small primary" onClick=${() => answer(inpRef.current.value)}>Answer</button>
            <button class="small" onClick=${() => answer('')}>Let it choose</button>
          </div>`}
    </div>`;
}


function ReviewCard(props) {
  const m = props.m;
  const activeRev = S.review || (S.status && S.status.review) || null;
  const liveMatch = !!(activeRev && activeRev.pending
    && (m.review_id == null || activeRev.id === m.review_id));
  const outcome = m.outcome || (!liveMatch && activeRev && m.review_id != null
    && activeRev.id === m.review_id && activeRev.outcome ? activeRev.outcome : '');
  const pending = !outcome && liveMatch;
  const fileCount = typeof m.files === 'number' && !isNaN(m.files)
    ? m.files
    : (Array.isArray(m.files) ? m.files.length
       : (liveMatch && Array.isArray(activeRev.files)
          ? activeRev.files.filter((f) => !f.source).length : null));
  const hunkNote = (typeof m.hunks_accepted === 'number'
    && typeof m.hunks_total === 'number'
    && m.hunks_total > 0 && m.hunks_accepted < m.hunks_total)
    ? ' (accepted ' + m.hunks_accepted + ' of ' + m.hunks_total + ' hunks)'
    : '';
  const title = pending
    ? (fileCount != null
       ? 'Review ready \u2014 ' + fileCount + ' file' + (fileCount === 1 ? '' : 's')
       : 'Review ready')
    : outcome === 'applied' ? 'Changes accepted' + hunkNote
    : outcome === 'timeout' ? 'Review timed out'
    : outcome === 'cancelled' || outcome === 'rejected' ? 'Changes rejected'
    : (fileCount != null
       ? 'Review (' + fileCount + ' file' + (fileCount === 1 ? '' : 's') + ')'
       : 'Review');
  const cardCls = pending ? ''
    : (outcome === 'applied' ? 'applied' : 'rejected');
  return html`
    <div class=${'card ' + cardCls}>
      <div class="title">${title}</div>
      <div class="muted small-text">${m.detail || m.text}</div>
      ${pending ? html`<div class="row">
        <button class="small primary" disabled=${!!S.ui.reviewBusy} onClick=${() => decide('apply')}>${S.ui.reviewBusy ? PDC.t('gui.diff.applying', null, 'Applying\u2026') : PDC.t('gui.diff.accept', null, 'Apply')}</button>
        <button class="small danger" disabled=${!!S.ui.reviewBusy} onClick=${() => decide('reject')}>${PDC.t('gui.diff.reject', null, 'Reject')}</button>
        ${S.ui.reviewConflict ? html`<button class="small" disabled=${!!S.ui.reviewBusy} onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>` : null}
        <button class="small ghost" onClick=${() => { S.ui.diffOpen = true; setView('diff'); }}>${PDC.t('gui.diff.open_review', null, 'Open review')}</button>
      </div>` : null}
    </div>`;
}


function refinePrompt() {
  const el = $('input');
  const text = ((el && el.value) || '').trim();
  if (!text || S.ui.refining) return;
  S.ui.refining = true;
  emit();
  const profile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (S.status.profile || '');
  PDC.api('/api/spec/refine', { prompt: text, mode: S.mode, profile: profile }).then((j) => {
    S.ui.refining = false;
    if (j._status !== 200 || !j.ok || !j.refined) {
      PDC.toast(j.detail || 'The spec architect did not answer.', true);
      emit();
      return;
    }
    if (S.ui.previousPrompt == null && el) S.ui.previousPrompt = el.value;
    if (el) el.value = j.refined;
    S.drafts[S.mode] = j.refined;
    writeDraft(j.refined);
    // A full spec is many lines: if the composer is compact, grow it just
    // enough to read what came back (never shrink a user's larger setting).
    if ((j.refined.match(/\n/g) || []).length > 8 && composerHeightNow() < 220) {
      setComposerH(260, true);
    }
    PDC.toast(j.contracts && j.contracts.length
      ? 'Refined \u00b7 ' + j.contracts.length + ' interface contract(s) fixed'
      : 'Refined into a full spec.');
    emit();
  }, () => {
    S.ui.refining = false;
    PDC.toast('The GUI server did not answer.', true);
    emit();
  });
}


function undoRefine() {
  if (S.ui.previousPrompt == null) return;
  const el = $('input');
  if (el) el.value = S.ui.previousPrompt;
  S.drafts[S.mode] = S.ui.previousPrompt;
  writeDraft(S.ui.previousPrompt);
  S.ui.previousPrompt = null;
  emit();
}


function toggleCreative() {
  S.creative = !S.creative;
  lsSet('pedacito_creative', S.creative ? '1' : '0');
  emit();
}


let ctxSuggestTimer = 0;


function contextMention(text, caret) {
  const before = String(text || '').slice(0, caret == null ? String(text || '').length : caret);
  const qm = before.match(/(^|[\s([{,;:])@"([^"\n]*)$/);
  if (qm) return { query: qm[2], start: qm.index + qm[1].length, end: caret, quoted: true };
  const m = before.match(/(^|[\s([{,;:])@([^\s\]\)},;"']*)$/);
  if (!m) return null;
  return { query: m[2], start: m.index + m[1].length, end: caret, quoted: false };
}


function clearContextSuggest() {
  S.ui.suggestSeq = (S.ui.suggestSeq || 0) + 1;
  if (S.ui.suggest) { S.ui.suggest = null; emit(); }
}


function requestContextSuggest(text, caret) {
  const m = contextMention(text, caret);
  if (!m) { clearContextSuggest(); return; }
  const seq = (S.ui.suggestSeq || 0) + 1;
  S.ui.suggestSeq = seq;
  clearTimeout(ctxSuggestTimer);
  ctxSuggestTimer = setTimeout(() => {
    PDC.api('/api/context/suggest?q=' + encodeURIComponent(m.query)).then((j) => {
      if (seq !== S.ui.suggestSeq) return;      // a newer keystroke won
      const items = (j.items || j.suggestions || []).slice(0, 20);
      S.ui.suggest = items.length
        ? { items: items, index: 0, start: m.start, end: m.end, query: m.query }
        : null;
      emit();
    }, () => { if (seq === S.ui.suggestSeq) { S.ui.suggest = null; emit(); } });
  }, 70);
}


function formatPinnedToken(rawInsert) {
  const s = String(rawInsert || '').trim();
  const bare = s.replace(/^@/, '').replace(/^"([\s\S]*)"$/, '$1');
  if (!bare) return '';
  if (/[\s\u00a0]/.test(bare)) return '@"' + bare.replace(/"/g, '\\"') + '"';
  return '@' + bare;
}

function escapeRegExp(s) {
  return String(s || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function stripPinnedTokenFromText(text, pin) {
  let out = String(text || '');
  if (!pin || !out) return out;
  const raw = String(pin.insert || pin.label || '').trim().replace(/^@/, '').replace(/^"([\s\S]*)"$/, '$1');
  const candidates = [];
  if (pin.insertedToken) candidates.push(String(pin.insertedToken));
  if (raw) {
    candidates.push('@"' + raw.replace(/"/g, '\\"') + '"');
    candidates.push('@' + raw);
  }
  const seen = new Set();
  for (let i = 0; i < candidates.length; i += 1) {
    const tok = candidates[i];
    if (!tok || seen.has(tok)) continue;
    seen.add(tok);
    const rx = new RegExp('(^|[\\s(\\[\\{,;:])' + escapeRegExp(tok) + '(?=$|[\\s)\\]\\},;:.!?])', 'g');
    let hit = false;
    out = out.replace(rx, (m, lead) => {
      hit = true;
      return lead;
    });
    if (hit) {
      out = out.replace(/ {2,}/g, (spaces, idx, full) => {
        const lineStart = full.lastIndexOf('\n', idx - 1) + 1;
        return idx === lineStart ? spaces : ' ';
      });
      out = out.replace(/^ +(?=\S)/, '');
      out = out.replace(/[ \t]+$/g, '');
      break;
    }
  }
  return out;
}

function insertPinned(item) {
  const ta = inputEl || $('input');
  const st = S.ui.suggest;
  if (!ta || !st) return;
  const text = ta.value || '';
  const formatted = formatPinnedToken(item.insert || ('@' + item.label));
  const token = formatted + ' ';
  const before = text.slice(0, st.start), after = text.slice(st.end);
  ta.value = before + token + after;
  const pos = (before + token).length;
  try { ta.setSelectionRange(pos, pos); } catch (e) {}
  ta.focus();
  S.drafts[S.mode] = ta.value;
  writeDraft(ta.value);
  S.ui.suggest = null;
  S.ui.suggestSeq = (S.ui.suggestSeq || 0) + 1;
  if (!S.pinned.some((p) => p.insert === item.insert)) {
    S.pinned.push({ kind: item.kind, label: item.label,
                    insert: item.insert, insertedToken: formatted,
                    detail: item.detail || '' });
  }
  emit();
}


function removePinned(i) {
  const removed = S.pinned.splice(i, 1)[0];
  if (removed) {
    const ta = inputEl || $('input');
    const cur = ta ? ta.value : (S.drafts[S.mode] || '');
    const next = stripPinnedTokenFromText(cur, removed);
    if (next !== cur) {
      if (ta) ta.value = next;
      S.drafts[S.mode] = next;
      writeDraft(next);
    }
  }
  emit();
}

function clearPinned() {
  const list = S.pinned.slice();
  S.pinned = [];
  if (list.length) {
    const ta = inputEl || $('input');
    let cur = ta ? ta.value : (S.drafts[S.mode] || '');
    list.forEach((pin) => { cur = stripPinnedTokenFromText(cur, pin); });
    if (ta) ta.value = cur;
    S.drafts[S.mode] = cur;
    writeDraft(cur);
  }
  emit();
}


let slashCommandsCache = { root: '', items: null, loadedAt: 0 };

function loadSlashCommands(force) {
  const root = String((S.status && S.status.root) || '');
  const fresh = !force && slashCommandsCache.items !== null
    && slashCommandsCache.root === root
    && (Date.now() - slashCommandsCache.loadedAt) < 10000;
  if (fresh) return Promise.resolve(slashCommandsCache.items);
  return PDC.api('/api/commands').then((j) => {
    const items = (j && j.ok && Array.isArray(j.commands)) ? j.commands : [];
    slashCommandsCache = { root, items, loadedAt: Date.now() };
    return items;
  }, () => (slashCommandsCache.items || []));
}

function slashMention(text, caret) {
  const raw = String(text || '');
  const pos = caret == null ? raw.length : caret;
  const before = raw.slice(0, pos);
  if (!before.startsWith('/')) return null;
  if (/[\s\n]/.test(before)) return null;
  return { query: before.slice(1).toLowerCase(), end: pos };
}

function clearSlashSuggest() {
  if (S.ui.slashSuggest) { S.ui.slashSuggest = null; emit(); }
}

function requestSlashSuggest(text, caret) {
  const m = slashMention(text, caret);
  if (!m) { clearSlashSuggest(); return; }
  loadSlashCommands(false).then((cmds) => {
    const curTa = inputEl || $('input');
    const curText = curTa ? curTa.value : text;
    const curPos = curTa ? curTa.selectionStart : caret;
    const curM = slashMention(curText, curPos);
    if (!curM) { clearSlashSuggest(); return; }
    const q = curM.query;
    const matches = (cmds || []).filter((c) => (
      !q
      || String(c.name || '').toLowerCase().indexOf(q) >= 0
      || String(c.description || '').toLowerCase().indexOf(q) >= 0
    )).slice(0, 12);
    S.ui.slashSuggest = matches.length
      ? { items: matches, index: 0, query: q, end: curM.end }
      : null;
    emit();
  });
}

function splitCommandArguments(raw) {
  const text = String(raw || '').trim();
  if (!text) return [];
  const out = [];
  let cur = '';
  let quote = '';
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === quote) { quote = ''; continue; }
      if (ch === '\\' && quote === '"' && i + 1 < text.length) { cur += text[i + 1]; i += 1; continue; }
      cur += ch;
      continue;
    }
    if (ch === '"' || ch === "'") { quote = ch; continue; }
    if (/\s/.test(ch)) {
      if (cur) { out.push(cur); cur = ''; }
      continue;
    }
    cur += ch;
  }
  if (cur) out.push(cur);
  return out;
}

function expandSlashTemplate(template, args) {
  const list = Array.isArray(args) ? args.map((x) => String(x)) : [];
  const joined = list.join(' ');
  return String(template || '').replace(/\$(ARGUMENTS|[1-9])\b/g, (match, token) => {
    if (token === 'ARGUMENTS') return joined;
    const idx = Number(token) - 1;
    return idx >= 0 && idx < list.length ? list[idx] : '';
  });
}

async function expandCustomSlashCommand(text) {
  const raw = String(text || '').trim();
  const m = /^\/([^\s]+)(?:\s+([\s\S]*))?$/.exec(raw);
  if (!m) return text;
  const name = String(m[1] || '').replace(/^\/+/, '').toLowerCase();
  if (!name) return text;
  let cmds = [];
  try { cmds = await loadSlashCommands(false); } catch (e) { cmds = []; }
  const cmd = (cmds || []).find((c) => {
    const cname = String(c.name || '').replace(/^\/+/, '').toLowerCase();
    const cslash = String(c.slash || '').replace(/^\/+/, '').toLowerCase();
    return cname === name || cslash === name;
  });
  if (!cmd) return text;
  const args = splitCommandArguments(m[2] || '');
  const expanded = expandSlashTemplate(cmd.body || '', args).trim();
  return expanded || text;
}

function insertSlashCommand(cmd) {
  const ta = inputEl || $('input');
  const st = S.ui.slashSuggest;
  if (!ta || !st || !cmd) return;
  const text = ta.value || '';
  const cleanName = String(cmd.name || cmd.slash || '').replace(/^\/+/, '');
  if (!cleanName) return;
  const insert = '/' + cleanName + ' ';
  const after = text.slice(st.end);
  const next = insert + (after ? after.replace(/^\s+/, '') : '');
  ta.value = next;
  const pos = insert.length;
  try { ta.setSelectionRange(Math.min(pos, next.length), Math.min(pos, next.length)); } catch (e) {}
  ta.focus();
  S.drafts[S.mode] = ta.value;
  writeDraft(ta.value);
  S.ui.slashSuggest = null;
  emit();
}


function openRulesDialog() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return; }
  PDC.api('/api/rules').then((j) => {
    if (j._status !== 200 || !j.ok) {
      PDC.toast(j.detail || 'Could not read project rules.', true);
      return;
    }
    const ta = h('textarea', { class: 'rules-editor', rows: '16',
      spellcheck: false, placeholder:
        'Project-specific rules every Task, Auto and Refine call must follow.\n' +
        'Examples:\n- Use pathlib, never os.path\n- Tests live in tests/ and use pytest\n' +
        '- Never edit generated files under build/',
      value: j.text || '' });
    const info = h('p', { class: 'muted small-text', style: 'margin:0 0 8px',
      text: 'Saved as .pedacito/rules.md and injected into the static prompt prefix, ' +
            'so it rides the cached KV prefix on local and local-moe servers.' });
    const note = h('p', { class: 'muted small-text', style: 'margin:8px 0 0',
      text: 'Empty content clears the file.' });
    PDC.modal('Project Rules (.pedacito/rules.md)',
      h('div', {}, info, ta, note), [
        { label: 'Cancel' },
        { label: 'Clear', danger: true, stay: true, onclick: () => { ta.value = ''; ta.focus(); } },
        { label: 'Save rules', primary: true, stay: true, onclick: (close) => {
            PDC.api('/api/rules', { text: ta.value }).then((r) => {
              if (r._status !== 200 || !r.ok) {
                PDC.toast(r.detail || 'Could not save rules.', true);
                return;
              }
              PDC.toast(r.exists ? 'Project rules saved.' : 'Project rules cleared.');
              close();
            }, () => PDC.toast('The GUI server did not answer.', true));
          } },
      ], { wide: true });
  });
}


// ---- busy-session prompt queue (WP-5403) ----
// Follow-up prompts parked while a job runs; they auto-fire in order once it
// settles cleanly (a user Stop/Cancel leaves them intact). Backed by
// GET/POST /api/sessions/<id>/queue in gui/server.py. All queued text renders
// through text interpolation (never innerHTML).
function queueEndpoint(action, body) {
  return PDC.api('/api/sessions/' + encodeURIComponent(S.activeSessionId) + '/queue',
                 Object.assign({ action: action }, body || {}));
}
let queueInFlight = false;

async function queuePrompt() {
  const text = (S.drafts[S.mode] || '').trim();
  if (handleSideCommand(text)) return;
  if (queueInFlight) return;
  if ((S.attachments || []).some((a) => a && a._pending)) {
    PDC.toast(PDC.t('gui.attach.pending', null, 'Wait for attachments to finish loading.'), true);
    return;
  }
  if (!text && !S.attachments.length) { PDC.toast(PDC.t('gui.queue.empty', null, 'Type a follow-up prompt first.'), true); return; }
  // Preserve the user's chosen mode verbatim: never coerce New/unknown modes to
  // Task. The server refuses modes it cannot queue (with a visible, recoverable
  // error), and a rejected item stays editable in the composer.
  const mode = MODES[S.mode] ? MODES[S.mode].api : S.mode;
  const pinned = (S.pinned || []).map((p) => p.insert || p.label).filter(Boolean)
    .map((s) => String(s).replace(/^@/, '').replace(/^"([\s\S]*)"$/, '$1'));
  const attachments = (S.attachments || []).map(wireAttachmentItem);
  const profile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (S.status.profile || '');
  if (attachments.some((a) => a && a.kind === 'image')) {
    const vis = profileSupportsVision(S.status, profile);
    if (!vis.ok) {
      const es = PDC.lang === 'es';
      PDC.toast(es
        ? 'El perfil "' + (vis.profile || vis.model || 'actual') + '" es solo de texto y no admite im\u00e1genes.'
        : 'Profile "' + (vis.profile || vis.model || 'current') + '" is text-only and does not support images.', true);
      return;
    }
  }
  // Preserve every composer option (Plan-only, verification command, limits,
  // creative, pins, attachments) so a queued follow-up keeps user intent.
  const options = {};
  (OPTS[S.mode] || []).forEach((d) => { options[d.k] = opt(S.mode, d.k); });
  if (S.mode === 'plan') { options.plan_only = true; options.apply = false; }
  if (S.mode === 'auto') { options.plan_only = !!options.plan_only; options.apply = !options.plan_only; }
  const payload = {
    text: S.drafts[S.mode] ? String(S.drafts[S.mode]) : '(attached files)',
    mode: mode,
    pinned: pinned,
    attachments: attachments,
    creative: !!S.creative,
    options: options,
    profile: profile,
  };
  if (estimateJsonBytes(payload) > MAX_GUI_BODY_BYTES) {
    PDC.toast(PDC.lang === 'es'
      ? 'La solicitud en cola supera el l\u00edmite de 60 MiB.'
      : 'Queued request exceeds the 60 MiB limit.', true);
    return;
  }
  queueInFlight = true;
  const capturedScope = currentScope();
  const capturedEpoch = RT.sessionEpoch;
  const capturedRev = RT.composerRev;
  try {
    const textPreview = composeTextPreview(text, attachments);
    if (textPreview.totalChars > MAX_COMPOSE_TEXT_CHARS) {
      const proceed = await askTruncatedInputDecision(textPreview);
      if (!proceed) return;
      payload.options.acknowledge_truncation = true;
      payload.options.allow_truncate = true;
    }
    const rawText = payload.text;
    const j = await (composerControl('queue_next', payload) || queueEndpoint('enqueue', payload));
    if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not queue the prompt.', true); return; }
    if (j.item && j.item.id) RT.rawQueueTexts.set(j.item.id, rawText);
    if (RT.sessionEpoch === capturedEpoch && RT.composerRev === capturedRev) {
      clearScopedDraft(capturedScope);
      S.drafts[S.mode] = '';
      if (inputEl) inputEl.value = '';
      S.attachments = [];
      S.pinned = [];
    }
    refreshState();
  } finally {
    queueInFlight = false;
  }
}
function editQueuedPrompt(item) {
  const displayText = item.text || '';
  const rawText = RT.rawQueueTexts.get(item.id) || '';
  const hasRedacted = hasRedactedPlaceholder(displayText);
  const es = PDC.lang === 'es';
  const note = hasRedacted
    ? (rawText
        ? (es ? 'Las porciones redactadas se conservan autom\u00e1ticamente al guardar.'
              : 'Redacted portions are preserved automatically on save.')
        : (es ? 'Contiene texto redactado del servidor: sustituye el marcador si editas esa parte o cancela.'
              : 'Contains server-redacted segments: replace the placeholder if changing that part, or cancel.'))
    : '';
  PDC.prompt(
    PDC.t('gui.queue.edit_prompt', null, 'Edit queued prompt'),
    displayText,
    PDC.t('common.save', null, 'Save'),
    '',
    {
      multiline: true,
      preserveWhitespace: true,
      noPersona: true,
      note: note,
      validate: (nextVal) => {
        if (!String(nextVal || '').trim()) {
          return es ? 'El texto no puede estar vac\u00edo.' : 'Prompt text cannot be empty.';
        }
        if (hasRedacted && !rawText && nextVal !== displayText && hasRedactedPlaceholder(nextVal)) {
          return es
            ? 'No se puede sobrescribir una porci\u00f3n redactada con su marcador tras recargar.'
            : 'Cannot overwrite redacted portions with display placeholders after reload.';
        }
        return '';
      },
    }
  ).then((edited) => {
    if (edited == null) return;
    if (edited === displayText) return;
    const finalText = rawText ? restoreRedactedQueueText(edited, displayText, rawText) : edited;
    queueEndpoint('edit', { item_id: item.id, text: finalText }).then((j) => {
      if (!j.ok) PDC.toast(j.detail || 'Could not edit the queued prompt.', true);
      else RT.rawQueueTexts.set(item.id, finalText);
      refreshState();
    });
  });
}
function cancelQueuedPrompt(item) {
  queueEndpoint('cancel', { item_id: item.id }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not cancel the queued prompt.', true);
    else if (item && item.id) RT.rawQueueTexts.delete(item.id);
    refreshState();
  });
}
function clearQueuedPrompts() {
  queueEndpoint('clear').then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not clear the queue.', true);
    else RT.rawQueueTexts.clear();
    refreshState();
  });
}
let queueDragItemId = null;
function reorderQueuedPrompt(item, direction) {
  const payload = typeof direction === 'number'
    ? { item_id: item.id, index: direction }
    : { item_id: item.id, direction: direction };
  queueEndpoint('reorder', payload).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not reorder the queue.', true);
    refreshState();
  });
}
function PromptQueueDrawer() {
  const queue = (S.status.prompt_queue || []);
  if (!queue.length) return null;
  return html`
    <div id="promptQueue" role="region" aria-label=${PDC.t('gui.queue.title', null, 'Prompt queue')}>
      <div class="queue-head">
        <b>${PDC.t('gui.queue.title', null, 'Prompt queue')}</b>
        <span class="muted small-text">${PDC.t('gui.queue.hint', null, 'runs in order when the current job finishes')}</span>
        <button class="ghost small" onClick=${clearQueuedPrompts}>${PDC.t('gui.queue.clear', null, 'Clear')}</button>
      </div>
      ${queue.map((q, i) => html`
        <div key=${q.id || i} class="queue-item" draggable=${true}
             onDragStart=${(e) => { queueDragItemId = q.id; if (e.dataTransfer) { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', q.id || ''); } }}
             onDragOver=${(e) => { e.preventDefault(); }}
             onDrop=${(e) => { e.preventDefault(); const src = queueDragItemId; queueDragItemId = null; if (src && q.id && src !== q.id) { queueEndpoint('reorder', { item_id: src, index: i }).then((j) => { if (j && !j.ok) PDC.toast(j.detail || 'Could not reorder the queue.', true); refreshState(); }); } }}>
          <span class="queue-mode">${q.mode || 'task'}</span>
          ${q.held ? html`<span class="tag warn">Stopped · edit to requeue</span>` : null}
          ${((q.options && q.options.plan_only) || q.plan_only) ? html`<span class="tag warn queue-plan-only" title=${PDC.t('gui.queue.plan_only_title', null, 'plan only \u2014 writes the checklist, changes no files')}>${PDC.t('gui.queue.plan_only', null, 'plan only')}</span>` : null}
          <span class="queue-text" title=${q.text}>${q.text}</span>
          ${(q.attachments && q.attachments.length) ? html`<span class="muted small-text">\uD83D\uDCCE ${q.attachments.length}</span>` : null}
          <button class="ghost small queue-move" title=${PDC.t('gui.queue.move_up', null, 'Move up')}
                  aria-label=${PDC.t('gui.queue.move_up', null, 'Move up')} disabled=${i === 0}
                  onClick=${() => reorderQueuedPrompt(q, 'up')}>\u2191</button>
          <button class="ghost small queue-move" title=${PDC.t('gui.queue.move_down', null, 'Move down')}
                  aria-label=${PDC.t('gui.queue.move_down', null, 'Move down')} disabled=${i === queue.length - 1}
                  onClick=${() => reorderQueuedPrompt(q, 'down')}>\u2193</button>
          <button class="ghost small" title=${PDC.t('gui.queue.edit', null, 'Edit')} onClick=${() => editQueuedPrompt(q)}>${PDC.t('gui.queue.edit', null, 'Edit')}</button>
          <button class="ghost small" title=${PDC.t('gui.queue.cancel', null, 'Cancel')} onClick=${() => cancelQueuedPrompt(q)}>\u00d7</button>
        </div>`)}
    </div>`;
}


// The /btw side-question card: plain text only, collapsible with its close
// button. It sits above the composer and never joins the message list.
function BtwOverlay() {
  const b = S.btw;
  const closeRef = useRef(null);
  useEffect(() => {
    const prev = document.activeElement;
    if (closeRef.current) try { closeRef.current.focus({ preventScroll: true }); } catch (e) {}
    return () => {
      const active = document.activeElement;
      if (!active || active === document.body || (active.closest && active.closest('#btwOverlay'))) {
        const target = (prev && prev.isConnected && typeof prev.focus === 'function') ? prev : $('btwBtn');
        if (target && typeof target.focus === 'function') { try { target.focus({ preventScroll: true }); } catch (e) {} }
      }
    };
  }, []);
  return html`<div id="btwOverlay" class="btw-overlay" role="dialog" aria-label="Side question">
    <div class="btw-head">
      <b>/btw</b>
      <span class="muted small-text">${b.busy ? 'thinking\u2026' : (b.answer && b.answer.model ? b.answer.model : '')}</span>
      <button ref=${closeRef} class="small" title="Close" aria-label="Close" onClick=${btwClose}>\u00d7</button>
    </div>
    ${b.query ? html`<div class="btw-q"><span class="tag">question</span> ${b.query}</div>` : null}
    ${b.error ? html`<div class="note-box err">${b.error}</div>` : null}
    ${b.answer && !b.busy ? html`<div class="btw-a">${b.answer.answer}</div>` : null}
  </div>`;
}

// Hosted rate-limit pause card: a live countdown to reset_at plus the opt-in
// auto-continue toggle (POST /api/rate-limit/auto-resume). S.rateLimit is set
// by the rate_limit_pause SSE event and cleared ONLY by a real backend clear
// (rate_limit_resume / state.rate_limit === null) or a new run/session switch.
// The countdown clamps at 00:00 but never locally hides the card: the backend
// pause hook owns resume/clear, so the card stays truthful even if a cooldown
// elapsed while auto-resume was off.
function fmtRemaining(sec) {
  const t = Math.max(0, Math.ceil(sec));
  const hh = Math.floor(t / 3600), mm = Math.floor((t % 3600) / 60), ss = t % 60;
  const pad = (n) => String(n).padStart(2, '0');
  return (hh ? hh + ':' + pad(mm) : String(mm)) + ':' + pad(ss);
}

function RateLimitCard() {
  const rl = S.rateLimit;
  const [, setTick] = useState(0);
  const [busy, setBusy] = useState(false);
  const sawBackendRateLimit = useRef(false);
  const seenRateLimitRef = useRef(null);
  const backendRateLimit = S.status && Object.prototype.hasOwnProperty.call(S.status, 'rate_limit')
    ? S.status.rate_limit : undefined;
  useEffect(() => {
    if (!rl) return undefined;
    if (seenRateLimitRef.current !== rl) {
      seenRateLimitRef.current = rl;
      sawBackendRateLimit.current = false;
    }
    // The backend is authoritative: once /api/state has confirmed this job's
    // rate_limit, a later backend null (Stop, resume, completion) drops any
    // stale local card. Never clear from an older status snapshot that simply
    // predates the SSE rate_limit event that created the card.
    const backendJobId = backendRateLimit && backendRateLimit.job_id != null
      ? Number(backendRateLimit.job_id) : 0;
    const matchesJob = !!backendRateLimit
      && (!rl.jobId || !backendJobId || backendJobId === Number(rl.jobId));
    if (matchesJob) {
      sawBackendRateLimit.current = true;
    } else if (backendRateLimit === null && sawBackendRateLimit.current) {
      sawBackendRateLimit.current = false;
      // Confirm against the current backend snapshot before dropping the card:
      // an out-of-order /api/state response from before the 429 can still
      // carry rate_limit=null after the SSE event already created the card.
      PDC.api('/api/state?lite=1').then((st) => {
        if (!st || st._status === 404) return;
        if (st.rate_limit == null) {
          if (S.rateLimit === rl) { S.rateLimit = null; emit(); }
        } else if (S.rateLimit === rl) {
          sawBackendRateLimit.current = true;
        }
      }, () => {});
      return undefined;
    }
    const tick = setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(tick);
  }, [rl, backendRateLimit]);
  if (!rl) return null;
  const toggle = (e) => {
    const box = e.currentTarget;
    setBusy(true);
    PDC.api('/api/rate-limit/auto-resume', { enabled: !!box.checked }, 'POST').then((j) => {
      if (j && j.ok) rl.auto_resume = !!j.auto_resume_rate_limits;
      else {
        box.checked = !!rl.auto_resume;
        PDC.toast(PDC.t('gui.rate_limit.toggle_failed', null, 'Could not change auto-continue.'), true);
      }
    }).catch(() => {
      box.checked = !!rl.auto_resume;
      PDC.toast(PDC.t('gui.rate_limit.toggle_failed', null, 'Could not change auto-continue.'), true);
    }).finally(() => { setBusy(false); emit(); });
  };
  const provider = rl.provider || PDC.t('gui.rate_limit.provider_fallback', null, 'hosted provider');
  const terminal = !!(S.status && !S.status.job
    && (S.status.terminal_status === 'blocked' || S.status.terminal_status === 'paused_rate_limit'));
  return html`
    <div id="rateLimitCard" role="status">
      <div class="rl-main">
        <b>${PDC.t('gui.rate_limit.title', null, 'Rate limited')}</b>
        <span class="muted">${provider}</span>
        <span class="rl-countdown">${PDC.t('gui.rate_limit.resets_in', null, 'Limits reset in')} ${fmtRemaining(rl.reset_at - Date.now() / 1000)}</span>
      </div>
      ${terminal ? html`<div class="muted small-text rl-terminal-hint">${PDC.lang === 'es'
        ? 'La tarea se detuvo; vuelve a ejecutarla cuando pase el l\u00edmite.'
        : 'The task stopped. Re-run it after the cooldown.'}</div>`
      : html`<label class="chip composer-toggle" title=${PDC.t('gui.rate_limit.auto_resume_title', null, 'Resume this task automatically when the provider cooldown expires. Off = the task stays paused until you run it again.')}>
        <input type="checkbox" checked=${!!rl.auto_resume} disabled=${busy} onChange=${toggle} />
        <b>${PDC.t('gui.rate_limit.auto_resume', null, 'Auto-continue when limits reset')}</b>
      </label>`}
    </div>`;
}

// Push-to-talk dictation. Audio is captured with MediaRecorder, decoded and
// resampled to 16 kHz mono WAV in the page, then POSTed to the loopback
// /api/voice/transcribe endpoint. The transcript is inserted into the draft
// and never sent automatically.
const DICTATION_RATE = 16000;
const DICTATION_MAX_MS = 60000;

function encodeWav(samples, rate) {
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const v = new DataView(buf);
  const str = (o, text) => { for (let i = 0; i < text.length; i++) v.setUint8(o + i, text.charCodeAt(i)); };
  str(0, 'RIFF'); v.setUint32(4, 36 + samples.length * 2, true); str(8, 'WAVE');
  str(12, 'fmt '); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true);
  v.setUint16(34, 16, true); str(36, 'data'); v.setUint32(40, samples.length * 2, true);
  for (let i = 0, o = 44; i < samples.length; i++, o += 2) {
    const x = Math.max(-1, Math.min(1, samples[i]));
    v.setInt16(o, x < 0 ? x * 0x8000 : x * 0x7fff, true);
  }
  return buf;
}

async function blobToWavBase64(blob) {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const Offline = window.OfflineAudioContext || window.webkitOfflineAudioContext;
  if (!Ctx || !Offline) throw new Error('unsupported');
  const ctx = new Ctx();
  let decoded;
  try { decoded = await ctx.decodeAudioData(await blob.arrayBuffer()); }
  finally { ctx.close().catch(() => {}); }
  const off = new Offline(1, Math.max(1, Math.ceil(decoded.duration * DICTATION_RATE)), DICTATION_RATE);
  const src = off.createBufferSource();
  src.buffer = decoded;
  src.connect(off.destination);
  src.start();
  const rendered = await off.startRendering();
  const bytes = new Uint8Array(encodeWav(rendered.getChannelData(0), DICTATION_RATE));
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

function insertDictation(text) {
  const base = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
  const next = base + (base && !/\s$/.test(base) ? ' ' : '') + text;
  S.drafts[S.mode] = next;
  if (inputEl) { inputEl.value = next; inputEl.focus(); }
  writeDraft(next);
  if (S.mode === 'auto') scheduleModeCheck(next);
  emit();
}

function VoiceMic(props) {
  const [st, setSt] = useState({ available: false, recording: false, busy: false });
  const live = useRef(null);
  const alive = useRef(true);
  const voiceTokenRef = useRef(0);
  const sRoot = (S.status && S.status.root) || '';
  const sThread = (S.status && S.status.active_thread_id) || '';

  const abortActiveCapture = () => {
    voiceTokenRef.current += 1;
    const cap = live.current;
    live.current = null;
    if (cap) {
      cap.aborted = true;
      clearTimeout(cap.timer);
      try { cap.recorder.onstop = null; } catch (e) {}
      try { cap.recorder.stop(); } catch (e) { /* already inactive */ }
      try { cap.stream.getTracks().forEach((t) => t.stop()); } catch (e) {}
    }
    if (alive.current) setSt((x) => (x.recording || x.busy ? { ...x, recording: false, busy: false } : x));
  };

  useEffect(() => {
    alive.current = true;
    PDC.api('/api/voice/status', undefined, 'GET').then((j) => {
      if (alive.current && j && j.available === true) setSt((x) => ({ ...x, available: true }));
    }).catch(() => {});
    return () => {
      alive.current = false;
      abortActiveCapture();
    };
  }, []);

  // I1: Switching conversations/projects/threads/mode aborts active dictation,
  // closes mic tracks, clears the mic indicator, and drops pending transcriptions.
  useEffect(() => {
    abortActiveCapture();
  }, [S.activeSessionId, sRoot, sThread, S.mode]);

  const finish = async (cap) => {
    try { cap.stream.getTracks().forEach((t) => t.stop()); } catch (e) {}
    if (!alive.current || cap.aborted || cap.token !== voiceTokenRef.current || !isComposerOriginMatch(cap.origin)) {
      if (alive.current && !cap.aborted) setSt((x) => ({ ...x, recording: false, busy: false }));
      return;
    }
    try {
      if (!cap.chunks.length) {
        PDC.toast(PDC.t('gui.voice.no_audio', null, 'No audio was captured.'), true);
        return;
      }
      const blob = new Blob(cap.chunks, { type: cap.recorder.mimeType || 'audio/webm' });
      const audio = await blobToWavBase64(blob);
      if (!alive.current || cap.aborted || cap.token !== voiceTokenRef.current || !isComposerOriginMatch(cap.origin)) return;
      const j = await PDC.api('/api/voice/transcribe', {
        audio, sample_rate: DICTATION_RATE, channels: 1 }, 'POST');
      if (!alive.current || cap.aborted || cap.token !== voiceTokenRef.current || !isComposerOriginMatch(cap.origin)) return;
      const text = String((j && j.text) || '').trim();
      if (j && j.ok && text) insertDictation(text);
      else if (j && j.ok) PDC.toast(PDC.t('gui.voice.no_speech', null, 'No speech was recognized.'), true);
      else PDC.toast(PDC.t('gui.voice.failed', null, 'Dictation failed.') + ' ' + String((j && j.error) || ''), true);
    } catch (e) {
      if (alive.current && !cap.aborted && cap.token === voiceTokenRef.current && isComposerOriginMatch(cap.origin)) {
        PDC.toast(PDC.t('gui.voice.failed', null, 'Dictation failed.'), true);
      }
    } finally {
      if (alive.current && cap.token === voiceTokenRef.current) setSt((x) => ({ ...x, busy: false }));
    }
  };

  const stop = () => {
    const cap = live.current;
    if (!cap) return;
    live.current = null;
    clearTimeout(cap.timer);
    setSt((x) => ({ ...x, recording: false, busy: true }));
    cap.recorder.onstop = () => finish(cap);
    try { cap.recorder.stop(); } catch (e) { finish(cap); }
  };

  const start = async () => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      PDC.toast(PDC.t('gui.voice.unsupported', null, 'Microphone capture is not supported in this window.'), true);
      return;
    }
    const token = ++voiceTokenRef.current;
    const origin = captureComposerOrigin();
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      const denied = e && (e.name === 'NotAllowedError' || e.name === 'SecurityError');
      PDC.toast(denied
        ? PDC.t('gui.voice.denied', null, 'Microphone permission was denied.')
        : PDC.t('gui.voice.no_mic', null, 'No microphone is available.'), true);
      return;
    }
    if (!alive.current || token !== voiceTokenRef.current || !isComposerOriginMatch(origin)) {
      try { stream.getTracks().forEach((t) => t.stop()); } catch (e) {}
      return;
    }
    let recorder;
    try {
      recorder = new MediaRecorder(stream);
    } catch (e) {
      try { stream.getTracks().forEach((t) => t.stop()); } catch (err) {}
      PDC.toast(PDC.t('gui.voice.unsupported', null, 'Microphone capture is not supported in this window.'), true);
      return;
    }
    const cap = { recorder, stream, chunks: [], timer: 0, token, origin, aborted: false };
    recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) cap.chunks.push(ev.data); };
    live.current = cap;
    recorder.start();
    cap.timer = setTimeout(stop, DICTATION_MAX_MS);
    setSt((x) => ({ ...x, recording: true }));
  };

  const toggle = () => {
    if (st.busy) return;
    if (st.recording) stop(); else start();
  };
  return html`
    <button id="micBtn" class=${'ghost' + (st.recording ? ' recording' : '')}
            hidden=${!st.available}
            aria-pressed=${st.recording ? 'true' : 'false'}
            disabled=${st.busy}
            title=${PDC.t('gui.voice.title', null, 'Push to dictate: press to start, press again to stop. Speech is transcribed on this computer and added to the prompt; it is never sent automatically.')}
            onClick=${toggle}>${st.recording
              ? '\u23F9 ' + PDC.t('gui.voice.stop', null, 'Stop')
              : (st.busy ? '\u2026' : '\uD83C\uDFA4 ' + PDC.t('gui.voice.dictate', null, 'Dictate'))}</button>`;
}

function _initPreflightGrants(pf) {
  const grants = {};
  (pf.grant_options || []).forEach((g) => {
    if (g && g.key) grants[g.key] = !!(g.default_checked && !g.blocked);
  });
  return grants;
}

async function launchApprovedDelegation(pfState) {
  if (!pfState || !pfState.preflight || pfState.launching) return;
  const pf = pfState.preflight;
  const grants = { ...(pfState.grants || {}) };
  const s = S.status || {};
  const effectiveMode = pfState.mode || S.mode;
  const text = String(pfState.prompt || S.drafts[effectiveMode] || '').trim();
  const targetProfile = pfState.profile || (S.ui.pendingProfile !== null ? S.ui.pendingProfile : (s.profile || ''));
  const wireAttachments = (S.attachments || []).map(wireAttachmentItem);
  const runMode = pf.execution_mode === 'auto' ? 'auto' : (MODES[effectiveMode] ? MODES[effectiveMode].run : 'auto');
  const body = {
    mode: runMode,
    text: text,
    prompt: text,
    attachments: wireAttachments,
    profile: targetProfile,
    creative: !!S.creative,
    delegation_plan_id: pf.plan_id,
    local_schedule_mode: pfState.scheduleMode || '',
    approved_grants: grants,
  };
  (OPTS[effectiveMode] || []).forEach((d) => { body[d.k] = opt(effectiveMode, d.k); });
  if (pf.verification_command && !body.verify) body.verify = pf.verification_command;
  if (runMode === 'auto') {
    body.plan_only = !!(pf.auto_apply && pf.auto_apply.plan_only);
    body.apply = !body.plan_only;
    body.force_auto = true;
  }
  if (S.pinned && S.pinned.length) {
    body.pinned = S.pinned.map((p) => p.insert || p.label)
      .filter(Boolean).map((item) => String(item).replace(/^@/, '').replace(/^"([\s\S]*)"$/, '$1'));
  }

  pfState.launching = true;
  pfState.error = '';
  emit();
  const capturedScope = currentScope();
  const capturedEpoch = RT.sessionEpoch;
  const capturedRev = RT.composerRev;
  try {
    const pre = await securityPreflight(body);
    if (!pre || !pre.send) {
      pfState.launching = false;
      emit();
      return;
    }
    if (pre.choice === 'ack') body.acknowledge_secrets = true;
    else if (pre.choice === 'redact') body.redact_secrets = true;

    const endpoint = runMode === 'auto' ? '/api/auto' : '/api/chat';
    const r = await startRun(body, endpoint);
    if (r && r.ok) {
      S.ui.delegationPreflight = null;
      if (RT.sessionEpoch === capturedEpoch && RT.composerRev === capturedRev && S.mode === effectiveMode) {
        clearScopedDraft(capturedScope);
        S.drafts[effectiveMode] = '';
        if (inputEl) inputEl.value = '';
        S.attachments = [];
        S.pinned = [];
      }
      stick.current = true;
      emit();
      refreshState();
    } else {
      pfState.launching = false;
      pfState.error = (r && r.detail) || (PDC.lang === 'es' ? 'No se pudo iniciar la ejecucion.' : 'Could not launch delegation run.');
      emit();
    }
  } catch (e) {
    pfState.launching = false;
    pfState.error = PDC.t('errors.connection_failed', null, 'Could not reach the server.');
    emit();
  }
}

async function submitComposer() {
  const s = S.status || {};
  const j = job();
  let text = (S.drafts[S.mode] || '').trim();
  if (handleSideCommand(text)) return;
  if (S.btw.open && text) {
    await send();
    return;
  }
  const expandedSlash = await expandCustomSlashCommand(text);
  if (expandedSlash !== text) {
    text = expandedSlash;
    S.drafts[S.mode] = text;
    writeDraft(text);
    if (inputEl) inputEl.value = text;
  }
  if (j) {
    const steerable = j.kind === 'task' && s.allow_steering;
    if (steerable) await send();
    else await queuePrompt();
    return;
  }
  if (!text || !s.root || !s.has_index || S.mode === 'explain' || S.mode === 'how' || S.mode === 'new') {
    await send();
    return;
  }
  const targetProfile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (s.profile || '');
  const verify = (OPTS[S.mode] || []).some((d) => d.k === 'verify') ? (opt(S.mode, 'verify') || '') : '';
  const planOnly = S.mode === 'plan' || (S.mode === 'auto' && !!opt('auto', 'plan_only'));
  try {
    const pf = await PDC.api('/api/delegation/preflight', {
      prompt: text,
      mode: S.mode,
      profile: targetProfile,
      verify: verify,
      plan_only: planOnly,
      available_profiles: S.profile_availability || null,
    });
    if (!pf || !pf.ok || !pf.is_delegation) {
      await send();
      return;
    }
    const pfState = {
      preflight: pf,
      grants: _initPreflightGrants(pf),
      prompt: S.drafts[S.mode] || text,
      mode: S.mode,
      profile: targetProfile,
      launching: false,
      error: '',
    };
    const hasScheduleChoice = pf.schedule?.options.some(o => o.allowed && o.mode !== pf.schedule.mode);
    if (!hasScheduleChoice && pf.valid && pf.prior_authority_sufficient && !pf.requires_confirmation) {
      await launchApprovedDelegation(pfState);
      return;
    }
    S.ui.delegationPreflight = pfState;
    emit();
  } catch (e) {
    await send();
  }
}

function RunPreflightCard() {
  const pfState = S.ui && S.ui.delegationPreflight;
  if (!pfState || !pfState.preflight) return null;
  const pf = pfState.preflight;
  const es = PDC.lang === 'es';
  const parent = pf.parent || {};
  const workers = Array.isArray(pf.workers) ? pf.workers : [];
  const blockers = Array.isArray(pf.blockers) ? pf.blockers : [];
  const hosted = pf.hosted_context_sharing || {};
  const autoApply = pf.auto_apply || {};
  const budgets = pf.budgets || {};
  const grantOptions = Array.isArray(pf.grant_options) ? pf.grant_options : [];
  const grants = pfState.grants || {};
  const missingReqGrant = grantOptions.some((g) => g.required && !g.blocked && !grants[g.key]);
  const blocked = !pf.valid || blockers.length > 0 || missingReqGrant || !!pfState.launching;

  return html`
    <div id="runPreflightCard" class="note-box" role="region"
         aria-label=${es ? 'Preverificacion de ejecucion' : 'Run Preflight'}
         style="margin-bottom:8px;padding:10px 12px">
      <div class="row" style="margin-bottom:6px;gap:6px;align-items:center">
        <b>${es ? 'Preverificacion de ejecucion' : 'Run Preflight'}</b>
        <span class="tag">${pf.execution_mode === 'auto' ? 'Auto' : 'Task'}</span>
        ${loopPill(S.status, S.loop)}
        <span class="mono muted small-text grow">${pf.plan_id || ''}</span>
        <button id="cancelPreflightBtn" type="button" class="ghost small"
                disabled=${!!pfState.launching}
                onClick=${() => { S.ui.delegationPreflight = null; emit(); }}>${es ? 'Cancelar' : 'Cancel'}</button>
      </div>

      <div class="small-text" style="margin-bottom:6px">
        <b>${es ? 'Orquestador padre:' : 'Parent orchestrator:'}</b>
        ${' '}${parent.profile_name || '(none)'}${parent.model_id ? ' (' + parent.model_id + ')' : ''}
        <span class="tag" style="margin-left:4px">${parent.is_hosted ? (es ? 'alojado' : 'hosted') : 'local'}</span>
      </div>

      ${workers.length ? html`
        <div class="small-text" style="margin-bottom:6px">
          <b>${es ? 'Equipo de trabajadores:' : 'Worker roster:'}</b>
          <ul class="agent-files" style="margin:4px 0 0">
            ${workers.map((w) => {
              const p = w.profile || {};
              return html`<li key=${w.worker_id}>
                <span class="mono">${w.worker_id}</span>
                ${' · '}<span class="tag">${w.role}</span>
                ${' · '}<b>${p.profile_name || '?'}</b> (${p.model_id || '?'})
                ${' · '}<span class="tag">${p.is_hosted ? (es ? 'alojado' : 'hosted') : 'local'}</span>
                ${p.thinking_effort ? html`<span class="tag">${es ? 'esfuerzo: ' : 'effort: '}${p.thinking_effort}</span>` : null}
                ${w.role === 'verifier' ? html`<span class="tag">${w.independent_verification ? (es ? 'verificacion independiente' : 'independent') : (es ? 'misma familia' : 'same-family')}</span>` : null}
                ${(w.depends_on && w.depends_on.length) ? html`<span class="muted"> [${es ? 'depende de: ' : 'after: '}${w.depends_on.join(', ')}]</span>` : null}
              </li>`;
            })}
          </ul>
        </div>` : null}

      ${pf.schedule ? html`
        <fieldset class="small-text" disabled=${!!pfState.launching}>
          <legend>${PDC.t('gui.tools.schedule')}</legend>
          <label class="chk">
            <input type="radio" name="localSchedule" checked=${!pfState.scheduleMode}
              onChange=${() => { pfState.scheduleMode = ''; emit(); }} />
            ${PDC.t('gui.tools.auto')} · ${PDC.t('gui.tools.' + pf.schedule.mode)}
          </label>
          ${pf.schedule.options.map(o => html`
            <div key=${o.mode}>
              <label class="chk">
                <input type="radio" name="localSchedule" disabled=${!o.allowed}
                  checked=${pfState.scheduleMode === o.mode}
                  onChange=${() => { pfState.scheduleMode = o.mode; emit(); }} />
                ${PDC.t('gui.tools.' + o.mode)}
                ${o.allowed ? ' · ' + PDC.t('gui.tools.estimated') + ': ' + o.estimated_seconds + ' s · '
                  + PDC.t('gui.tools.loads') + ': ' + o.loads + '/' + o.swaps : ' · ' + o.reason}
              </label>
            </div>`)}
          <details><summary>${PDC.t('gui.tools.policy')} · ${pf.default_policy.mode}</summary>
            ${pf.schedule.reason} ${(pf.default_policy.reasons || []).join(' ')}
          </details>
        </fieldset>` : null}

      ${blockers.length ? html`
        <div id="delegationBlockers" class="note-box err small-text" role="alert" style="margin-bottom:6px">
          <b>${es ? 'Bloqueadores previos al lanzamiento:' : 'Pre-launch blockers:'}</b>
          <ul class="agent-files" style="margin:4px 0 0">
            ${blockers.map((b, i) => html`<li key=${i}><span class="mono">[${b.code}]</span> ${b.message}</li>`)}
          </ul>
        </div>` : null}

      <div class="muted small-text" style="margin-bottom:6px">
        <div>${hosted.summary || ''}</div>
        <div>${autoApply.summary || ''}</div>
        <div>
          <b>${es ? 'Verificacion:' : 'Verification:'}</b> ${pf.verification_command || (es ? 'ninguna' : 'none')}
          ${' · '}<b>${es ? 'Presupuestos:' : 'Budgets:'}</b>
          ${budgets.max_cost_usd > 0 ? '$' + Number(budgets.max_cost_usd).toFixed(2) + ' cap · ' : ''}
          ${budgets.max_tokens > 0 ? budgets.max_tokens + ' tok · ' : ''}
          ${budgets.max_task_seconds || 5400}s ${es ? 'activo' : 'active'} / ${budgets.max_wait_seconds || 1800}s ${es ? 'espera' : 'wait'}
          ${budgets.max_steps ? ' · ' + budgets.max_steps + ' steps' : ''}
        </div>
      </div>

      ${grantOptions.length ? html`
        <div class="small-text" style="margin-bottom:8px;display:flex;flex-direction:column;gap:4px">
          <b>${es ? 'Autorizacion consolidada solo para esta ejecucion:' : 'Consolidated run-only confirmation:'}</b>
          ${grantOptions.map((g) => html`
            <label key=${g.key} class="chk">
              <input type="checkbox"
                     checked=${!!grants[g.key]}
                     disabled=${!!g.blocked || !!pfState.launching}
                     onChange=${(e) => {
                       pfState.grants = { ...grants, [g.key]: !!e.currentTarget.checked };
                       emit();
                     }} />
              <span>${es ? (g.label_es || g.label) : (g.label_en || g.label)}${g.blocked ? (es ? ' (bloqueado por politica)' : ' (blocked by policy)') : ''}</span>
            </label>`)}
          <span class="muted">${es ? 'Se aplica solo al entorno aislado de esta ejecucion; la configuracion global no cambia.' : 'Applies strictly to this isolated run config; global settings stay unchanged.'}</span>
        </div>` : null}

      ${pfState.error ? html`<div class="note-box err small-text" style="margin-bottom:6px">${pfState.error}</div>` : null}

      <div class="row" style="gap:8px;justify-content:flex-end">
        <button id="approvePreflightBtn" type="button" class="small primary"
                disabled=${blocked}
                onClick=${() => launchApprovedDelegation(pfState)}>
          ${pfState.launching
            ? (es ? 'Iniciando\u2026' : 'Launching\u2026')
            : (es ? 'Aprobar y ejecutar' : 'Approve & Run')}
        </button>
      </div>
    </div>`;
}

// W050: mobile soft-keyboard / rotation viewport handling. `window.visualViewport`
// reports the visible viewport above the software keyboard (and its offset when
// the browser pans); expose the keyboard inset as a CSS variable so the composer
// and Send/Stop controls stay reachable and the composer is scrolled into view.
const KEYBOARD_INSET_STYLE_ID = 'pvKeyboardInsetStyle';

function ensureKeyboardInsetStyle() {
  if (typeof document === 'undefined' || document.getElementById(KEYBOARD_INSET_STYLE_ID)) return;
  const st = document.createElement('style');
  st.id = KEYBOARD_INSET_STYLE_ID;
  st.textContent = `
    body.keyboard-open { height: var(--layout-viewport-height, 100vh); }
    body.keyboard-open #composer {
      position: fixed;
      left: var(--kb-left, 0px);
      width: var(--kb-width, 100%);
      bottom: var(--keyboard-inset, 0px);
      z-index: 40;
      max-height: var(--composer-max-h, calc(var(--vvh, 100dvh) - 8px));
      padding-bottom: calc(6px + env(safe-area-inset-bottom, 0px));
      flex: none;
      overflow-y: auto;
    }
    body.keyboard-open #messages {
      min-height: 0;
      padding-bottom: var(--keyboard-composer-h, 0px);
      scroll-padding-bottom: var(--keyboard-composer-h, 0px);
    }
    @media (max-width: 980px) {
      #composer { padding-bottom: calc(8px + var(--keyboard-inset, 0px) + env(safe-area-inset-bottom, 0px)); }
      body.keyboard-open #composer { left: 0; right: 0; width: auto; padding-bottom: calc(6px + env(safe-area-inset-bottom, 0px)); }
      body.keyboard-open #messages { min-height: 0; }
    }`;
  document.head.appendChild(st);
}

function syncKeyboardInset() {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  const vv = window.visualViewport;
  if (!vv) return;
  const root = document.documentElement;
  const layoutHeight = Math.max(0, Number(window.innerHeight) || Number(root.clientHeight) || 0);
  const vvHeight = Math.max(0, Number(vv.height) || 0);
  const offsetTop = Math.max(0, Number(vv.offsetTop) || 0);
  const inset = Math.max(0, Math.round(layoutHeight - vvHeight - offsetTop));
  root.style.setProperty('--layout-viewport-height', Math.round(layoutHeight) + 'px');
  root.style.setProperty('--vvh', Math.round(vvHeight) + 'px');
  root.style.setProperty('--keyboard-inset', inset + 'px');
  root.style.setProperty('--visual-viewport-top', Math.round(offsetTop) + 'px');
  const composerMaxH = vvHeight > 260
    ? Math.max(120, Math.round(vvHeight * 0.62))
    : Math.max(80, Math.round(vvHeight - 8));
  root.style.setProperty('--composer-max-h', composerMaxH + 'px');
  const keyboardOpen = inset > 1;
  if (document.body) document.body.classList.toggle('keyboard-open', keyboardOpen);
  const chatPanel = document.getElementById('chatPanel');
  if (chatPanel && keyboardOpen && window.innerWidth > 980) {
    const cr = chatPanel.getBoundingClientRect();
    root.style.setProperty('--kb-left', Math.round(cr.left) + 'px');
    root.style.setProperty('--kb-width', Math.max(240, Math.round(cr.width)) + 'px');
  } else {
    root.style.removeProperty('--kb-left');
    root.style.removeProperty('--kb-width');
  }
  const composer = document.getElementById('composer');
  if (composer) {
    composer.dataset.keyboardInset = String(inset);
    if (keyboardOpen) {
      const compH = Math.min(composerMaxH, Math.round(composer.getBoundingClientRect().height || 0));
      root.style.setProperty('--keyboard-composer-h', (compH > 0 ? compH + 8 : 0) + 'px');
      const reveal = () => {
        const target = document.getElementById('sendBtn') || composer;
        if (target && typeof target.scrollIntoView === 'function') {
          try { target.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (e) {}
        }
      };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(reveal);
      else reveal();
    } else {
      root.style.removeProperty('--keyboard-composer-h');
    }
  }
}

function installKeyboardInsetHandlers() {
  if (typeof window === 'undefined') return () => {};
  ensureKeyboardInsetStyle();
  syncKeyboardInset();
  const vv = window.visualViewport;
  const onViewport = () => syncKeyboardInset();
  if (vv) {
    vv.addEventListener('resize', onViewport);
    vv.addEventListener('scroll', onViewport);
  }
  window.addEventListener('resize', onViewport);
  window.addEventListener('orientationchange', onViewport);
  const onFocusIn = () => {
    if (vv) syncKeyboardInset();
  };
  document.addEventListener('focusin', onFocusIn);
  return () => {
    if (vv) {
      vv.removeEventListener('resize', onViewport);
      vv.removeEventListener('scroll', onViewport);
    }
    window.removeEventListener('resize', onViewport);
    window.removeEventListener('orientationchange', onViewport);
    document.removeEventListener('focusin', onFocusIn);
    document.documentElement.style.removeProperty('--keyboard-inset');
    if (document.body) document.body.classList.remove('keyboard-open');
    const composer = document.getElementById('composer');
    if (composer) delete composer.dataset.keyboardInset;
  };
}

// Reverse tabbing can leave a partially visible button clipped by the
// horizontal tool strip. Reveal it synchronously without moving focus.
function revealComposerTool(event) {
  event.target.scrollIntoView({ behavior: 'instant', block: 'nearest', inline: 'nearest' });
}

// WP-9900A: the two primary composer intents map onto the existing smart
// router, never onto new backend surfaces:
//   Build / Edit -> mode 'auto-route'  (api: auto-route; the router answers
//     read-only questions cleanly and routes real change requests through
//     Task/Auto so edits are applied and verified)
//   Plan / Ask   -> mode 'explain'     (api: ask; strictly read-only — the
//     backend ask path writes no files and never applies a diff)
// Every other mode (Task, Auto, Plan, New, Help) stays reachable through the
// existing #modePill dropdown, so nothing is lost.
function composerIntent() {
  if (S.mode === 'auto-route') return 'build';
  if (S.mode === 'explain') return 'plan';
  return '';
}

// Escape closes an expanded Power Options popover first (layered dismissal).
function closePowerOptions() {
  if (typeof document === 'undefined') return false;
  const el = document.getElementById('powerOptions');
  if (el && el.open) { el.open = false; S.ui.powerOpen = false; return true; }
  return false;
}

// WP-9901B Slice 4B: reviewer-profile choices for the Critic Pass group,
// sourced defensively from the status payload (profile_groups first, then the
// flat profiles list). Only ever rendered inside the Power Options popover.
function criticProfileChoices(s) {
  s = s || S.status || {};
  const names = [];
  const push = (n) => {
    n = String(n || '').trim();
    if (n && names.indexOf(n) < 0) names.push(n);
  };
  const pg = s.profile_groups && typeof s.profile_groups === 'object' ? s.profile_groups : {};
  ['local', 'hosted'].forEach((g) => (Array.isArray(pg[g]) ? pg[g] : []).forEach(push));
  (Array.isArray(s.profiles) ? s.profiles : []).forEach(push);
  return names;
}

// WP-9900A: compact Power Options disclosure in the mode bar. The details
// element is just the trigger; the open grid renders as the #powerBox
// overlay popover so it never occupies a composer row.
function PowerOptionsDrawer() {
  return html`
    <details id="powerOptions">
      <summary title=${PDC.t('gui.power.summary_title', null, 'Specialized and power controls: Batch Auto / PLAN.md, Creative, Critic Pass, Subagents, Loop override, Post-edit verify')}
               onClick=${() => {
                 const el = $('powerOptions');
                 S.ui.powerOpen = !(el && el.open);
                 emit();
               }}>
        <span aria-hidden="true">\u2699</span>
        ${PDC.t('gui.power.summary', null, 'Power options')}
        <span aria-hidden="true" class="power-caret">\u25BE</span>
      </summary>
    </details>`;
}

// WP-9900A: the specialized/power control grid. It renders inside the
// #powerBox overlay popover (anchored above the composer), never as a
// composer row, so open or closed it consumes no composer height.
function PowerGrid() {
  const planOnly = opt('auto', 'plan_only');
  const planFile = opt('auto', 'plan_file');
  const s = S.status || {};
  const setAutoOpt = (k, v) => {
    S.opts.auto = S.opts.auto || {};
    S.opts.auto[k] = v;
    saveOpts();
    emit();
  };
  // Loop Override: the execution-loop select only steers Task / Auto runs,
  // so it renders the real control in exactly those modes.
  const loopOpt = (S.mode === 'task' || S.mode === 'auto')
    ? (OPTS[S.mode] || []).find((o) => o.k === 'execution_mode') : null;
  return html`
    <div class="power-grid">
        <div class="power-group" id="powerBatchAuto">
          <b>${PDC.t('gui.power.batch_auto', null, 'Batch Auto / PLAN.md')}</b>
          <label class="chk power-note">
            <input type="checkbox" checked=${!!planOnly}
                   onChange=${(e) => setAutoOpt('plan_only', e.target.checked)} />
            ${PDC.t('gui.power.plan_only', null, 'Plan only (write the checklist, change no files)')}
          </label>
          <label class="power-note power-file">
            ${PDC.t('gui.power.plan_file', null, 'Existing plan file')}
            <input type="text" value=${String(planFile || '')} spellcheck="false"
                   placeholder=${PDC.t('gui.power.plan_file_ph', null, 'optional (default PLAN.md)')}
                   onInput=${(e) => setAutoOpt('plan_file', e.target.value)} />
          </label>
        </div>
        <div class="power-group" id="powerCreative">
          <b>${PDC.t('gui.power.creative', null, 'Creative')}</b>
          <button id="creativeBtn" type="button"
                  class=${'ghost small power-toggle' + (S.creative ? ' on' : '')}
                  aria-pressed=${S.creative ? 'true' : 'false'}
                  title=${PDC.t('gui.composer.creative_title', null, 'Creative / UI-polish mode: warmer sampling, a designer persona and full-page rewrites for UI work. Off = design tasks are still auto-detected.')}
                  onClick=${toggleCreative}>${S.creative ? '\u2728 ' + PDC.t('gui.composer.creative_on', null, 'Creative: on') : '\u2728 ' + PDC.t('gui.composer.creative', null, 'Creative')}</button>
        </div>
        <div class="power-group" id="powerCritic">
          <b>${PDC.t('gui.power.critic', null, 'Critic Pass')}</b>
          <label class="chk power-note" title=${PDC.t('gui.power.critic_title', null, 'Opt-in read-only Critic Pass: after the work finishes, a second adversarial reviewer profile audits the proposed diff against the stated requirements and test/lint evidence, and its findings are recorded with the result. The critic itself never writes files.')}>
            <input type="checkbox" checked=${!!s.critic_pass}
                   onChange=${(e) => setCriticPass(e.target.checked)} />
            <span>${PDC.t('gui.power.critic_toggle', null, 'Run read-only critic before finishing')}</span>
          </label>
          ${(criticProfileChoices(s).length
            ? html`<label class="power-note power-file">
                ${PDC.t('gui.power.critic_profile', null, 'Reviewer profile (optional)')}
                <select class="power-critic-profile" value=${String(s.critic_profile || '')}
                        onChange=${(e) => setCriticProfile(e.target.value)}>
                  <option value="">${PDC.t('gui.power.critic_profile_ph', null, 'same as active profile')}</option>
                  ${criticProfileChoices(s).map((n) => html`<option key=${n} value=${n} selected=${String(s.critic_profile || '') === n}>${n}</option>`)}
                </select>
              </label>`
            : html`<label class="power-note power-file">
                ${PDC.t('gui.power.critic_profile', null, 'Reviewer profile (optional)')}
                <input type="text" value=${String(s.critic_profile || '')} spellcheck="false"
                       placeholder=${PDC.t('gui.power.critic_profile_ph', null, 'same as active profile')}
                       onChange=${(e) => setCriticProfile(e.target.value)} />
              </label>`)}
        </div>
        <div class="power-group" id="powerRouting">
          <b>${PDC.t('gui.power.delegation', null, 'Delegation & verification')}</b>
          <label class="chip composer-toggle" id="autoRouteChip"
                title=${PDC.t('gui.auto_route_title', null, 'Specialist model delegation (auto_route_specialties): each task is sent to the model profile whose specialties fit it best (model-card tags, or explicit specialties in Settings \u2192 Profiles). Separate from chat-mode routing (Ask/Task/Auto/Plan). Switches happen at task boundaries only, with a clean VRAM handoff when the profiles share one local server.')}>
            <input type="checkbox" checked=${!!s.auto_route_specialties}
                   onChange=${(e) => setAutoRoute(e.target.checked)} />
            <b>\u2726 ${PDC.t('gui.auto_route', null, 'Auto-delegate')}</b>
          </label>
          <label class="chip composer-toggle" id="subagentsChip"
                title=${PDC.t('gui.subagents_title', null, 'Subagents (allow_subagents): allow the agent to spawn isolated worker subagents for parallel research, coding, or verification tasks.')}>
            <input type="checkbox" checked=${!!s.allow_subagents}
                   onChange=${(e) => setAllowSubagents(e.target.checked)} />
            <b>${PDC.t('gui.subagents', null, 'Subagents')}</b>
          </label>
          <label class="chip composer-toggle" id="postEditVerifyChip"
                title=${'Post-edit verification (auto_verify): '
                  + (s.auto_verify ? 'ON \u2014 ' + s.auto_verify : 'off')
                  + '. Detected test command: '
                  + (s.detected_test_command || 'none detected')
                  + '. The syntax, static and interface-contract gates and the scoped'
                  + ' impacted tests always run on every edit; the full suite is this'
                  + ' verify command.'}>
            <input type="checkbox" checked=${!!s.auto_verify}
                   onChange=${(e) => setPostEditVerify(e.target.checked)} />
            <b>${PDC.t('gui.post_edit_verify', null, 'Post-edit verify')}</b>
          </label>
        </div>
        <div class="power-group" id="powerLoop">
          <b>${PDC.t('gui.power.loop', null, 'Loop override')}</b>
          ${loopOpt ? html`<div class="power-loop-field"><${OptField} o=${loopOpt} /></div>`
            : html`<span class="muted small-text power-note">${PDC.t('gui.power.loop_hint', null, 'Applies to Task and Auto runs \u2014 pick that mode in the mode menu first.')}</span>`}
        </div>
      </div>`;
}

function Composer() {
  const s = S.status, j = job(), m = MODES[S.mode] || MODES['auto-route'];
  // WP-91101: an internal boot job (project open / index build / model check)
  // is not a chat run — never style the composer as "running", never show a
  // Stop button, and never offer "queue follow-up" against it.
  const bootJob = isInternalBootJob(j);
  const jChat = bootJob ? null : j;
  const taRef = useRef(null);
  const editorKey = scopeKey(currentScope());
  const dragDepthRef = useRef(0);
  const composingRef = useRef(false);
  const histRef = useRef({ index: -1, savedDraft: '' });
  const [menuOpen, setMenuOpen] = useState(false);
  const forceStopReady = useForceStopReady(jChat);
  useEffect(() => installKeyboardInsetHandlers(), []);
  // Restore before paint, including when Stop disabled and blurred the editor.
  // Selection can be restored without taking focus away from a dialog/button.
  useLayoutEffect(() => {
    const el = taRef.current;
    inputEl = el;
    histRef.current.index = -1;
    const onSelection = () => {
      if (!el.disabled && el === inputEl && editorKey === scopeKey(currentScope())) rememberComposerSelection(el);
    };
    el.addEventListener('selectionchange', onSelection);
    return () => {
      el.removeEventListener('selectionchange', onSelection);
      if (inputEl === el) inputEl = null;
    };
  }, [editorKey]);
  useLayoutEffect(() => {
    if (!composingRef.current && editorKey === scopeKey(currentScope()))
      restoreComposerEditor(taRef.current, true);
  }, [editorKey, RT.identityResolved, s.profile, S.connLost, j?.id, j?.cancelled, forceStopReady]);
  const rememberEditor = (e) => {
    // The previous textarea may fire blur/select while Preact replaces it.
    if (editorKey === scopeKey(currentScope())) rememberComposerSelection(e.target);
  };
  useEffect(() => {
    loadSlashCommands(true);
  }, [s.root]);
  useEffect(() => {                       // the mode menu: Tab / outside click close it
    if (!menuOpen) return undefined;
    const items = () => Array.from(document.querySelectorAll('#modeMenu [role="menuitemradio"]'));
    const onKey = (e) => {
      if (e.key === 'Tab') setMenuOpen(false);
      else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        const list = items();
        if (!list.length) return;
        e.preventDefault();
        const at = list.indexOf(document.activeElement);
        const next = e.key === 'ArrowDown' ? (at + 1) % list.length : (at <= 0 ? list.length - 1 : at - 1);
        list[next].focus();
      }
    };
    const onDown = (e) => {
      if (!e.target.closest || !e.target.closest('#modeBar, #modeMenu')) setMenuOpen(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    const current = document.querySelector('#modeMenu [aria-checked="true"]');
    if (current) current.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, [menuOpen]);
  const needIndex = s.root && !s.has_index && S.mode !== 'new' && S.mode !== 'how';
  const steerable = jChat && jChat.kind === 'task' && s.allow_steering;
  const hasImageProfile = Object.values(s.calibration || {}).some((c) => c && c.is_image_model);
  const setMode = (k) => {
    selectComposerMode(k);
    S.howDrawer.open = false;              // leaving legacy How closes its drawer
    if (k === 'new' && !opt('new', 'project')) {
      S.opts.new.project = s.suggested_new_project || '';
    }
    S.ui.previousPrompt = null;
    S.ui.modeConfirm = null;               // a mode switch drops the choice
    if (k !== 'auto') S.ui.modeCheck = null;
    else scheduleModeCheck(S.drafts.auto || '');
    lsSet('pedacito_mode', k);
    S.ui.optsOpen = false;
    emit();
  };
  const autoText = (S.drafts.auto || '').trim();
  const nudge = S.mode === 'auto' && !jChat && S.ui.modeCheck
    && S.ui.modeCheck.mismatch && S.ui.modeCheck.text === autoText
    && S.ui.autoAck !== autoText;
  const planning = (S.mode === 'auto' && !!opt('auto', 'plan_only'))
    || (S.mode === 'task' && opt('task', 'plan') === 'always');
  const sg = S.ui.suggest;
  const sl = S.ui.slashSuggest;
  const placeInputMenu = () => {
    const ta = taRef.current;
    if (!ta) return '';
    const r = ta.getBoundingClientRect();
    const panel = document.getElementById('chatPanel');
    const pr = panel ? panel.getBoundingClientRect()
      : { top: 0, bottom: window.innerHeight, left: 0, right: window.innerWidth };
    const pad = 8, gap = 4;
    const count = (sg && sg.items.length) || (sl && sl.items.length) || 1;
    const estH = Math.min(360, 46 + count * 28);
    const above = r.top - pr.top;
    const below = pr.bottom - r.bottom;
    let top, maxH;
    if (above >= below) {
      maxH = Math.max(60, Math.min(estH, above - pad));
      top = Math.max(pr.top + pad, r.top - gap - maxH);
    } else {
      top = r.bottom + gap;
      maxH = Math.max(60, Math.min(estH, pr.bottom - top - pad));
    }
    const left = Math.max(pr.left + pad, Math.min(r.left, pr.right - pad - r.width));
    const width = Math.max(120, Math.min(r.width, pr.right - pr.left - 2 * pad));
    return 'position:fixed;left:' + Math.round(left) + 'px;top:' + Math.round(top)
      + 'px;width:' + Math.round(width) + 'px;max-height:' + Math.round(maxH) + 'px;';
  };
  const ctxMenu = (!sg || !sg.items.length) ? null : html`
    <div id="ctxMenu" role="listbox" aria-label="Pin file, symbol or session context" style=${placeInputMenu()}>
      <div class="ctx-head">Pin context \u00B7 ${sg.query ? '@' + sg.query : 'files & symbols'}</div>
      ${sg.items.map((x, i) => html`
        <button key=${'ctx' + i} type="button" role="option"
                aria-selected=${i === sg.index ? 'true' : 'false'}
                class=${'ctx-item' + (i === sg.index ? ' on' : '')}
                onMouseDown=${(ev) => ev.preventDefault()}
                onClick=${() => insertPinned(x)}>
          <span class="ctx-kind">${x.kind === 'symbol' ? '\u0192' : x.kind === 'session' ? '\u25C9' : '\u25A4'}</span>
          <span class="ctx-label">${x.insert || ('@' + x.label)}</span>
          <span class="ctx-detail">${x.detail || ''}</span>
        </button>`)}
      <div class="ctx-foot">\u2191\u2193 move \u00B7 Enter/Tab insert \u00B7 Esc dismiss</div>
    </div>`;
  const slashMenu = (!sl || !sl.items.length || (sg && sg.items.length)) ? null : html`
    <div id="slashMenu" class="slash-menu" role="listbox" aria-label=${PDC.t('gui.slash.aria', null, 'Custom slash commands')} style=${placeInputMenu()}>
      <div class="ctx-head">${PDC.t('gui.slash.head', null, 'Slash templates')} \u00B7 /${sl.query || ''}</div>
      ${sl.items.map((c, i) => {
        const cleanName = String(c.name || '').replace(/^\/+/, '');
        return html`
        <button key=${'sl' + cleanName} type="button" role="option"
                aria-selected=${i === sl.index ? 'true' : 'false'}
                class=${'ctx-item' + (i === sl.index ? ' on' : '')}
                onMouseDown=${(ev) => ev.preventDefault()}
                onClick=${() => insertSlashCommand(c)}>
          <span class="ctx-label">${'/' + cleanName}</span>
          <span class="tag">${c.scope}</span>
          <span class="ctx-detail">${c.description || ''}</span>
        </button>`;
      })}
      <div class="ctx-foot">\u2191\u2193 move \u00B7 Enter/Tab expand \u00B7 Esc dismiss</div>
    </div>`;
  // Dismiss just one composer layer, even if focus is outside its trigger.
  useLayoutEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing || e.keyCode === 229 ||
          S.ui.paletteOpen || document.querySelector('.overlay')) return;
      const dropdown = document.querySelector('.menuwrap > .dropdown');
      if (dropdown) {
        // A workspace menu can already be visible before its effect binds
        // the document listener. Toggle the opener, never a menu action.
        const trigger = dropdown.parentElement.querySelector('.menubtn');
        trigger.click();
        trigger.querySelector('button')?.focus({ preventScroll: true });
      } else if (menuOpen) {
        setMenuOpen(false);
        $('modePill')?.focus({ preventScroll: true });
      } else if (S.ui.suggest) clearContextSuggest();
      else if (S.ui.slashSuggest) clearSlashSuggest();
      else if (S.ui.optsOpen) {
        S.ui.optsOpen = false;
        emit();
        $('optsBtn')?.focus({ preventScroll: true });
      } else if (closePowerOptions()) {
        // the drawer summary regains focus so keyboard users stay oriented
        $('powerOptions')?.querySelector('summary')?.focus({ preventScroll: true });
      } else if (S.ui.modeConfirm) {
        S.ui.modeConfirm = null;
        emit();
      } else if (S.btw.open && !e.target.closest?.('#helpDrawer')) btwClose();
      else if (S.howDrawer.open) helpToggle();
      else return;
      e.preventDefault();
      e.stopPropagation();
    };
    document.addEventListener('keydown', onKey, true);
    return () => document.removeEventListener('keydown', onKey, true);
  }, [menuOpen]);
  const optsBox = !S.ui.optsOpen ? null : (() => {
    let style = '';
    const panel = document.getElementById('chatPanel');
    const anchor = document.getElementById('optsBtn') || document.getElementById('composerBtns');
    // The popover's bottom edge stops above the mode bar so the mode pill and
    // the power-options trigger stay clickable while the options are open.
    const bar = document.getElementById('modeBar');
    const edge = (bar && bar.getBoundingClientRect().top || anchor && anchor.getBoundingClientRect().top) || 0;
    if (panel && anchor) {
      const pr = panel.getBoundingClientRect();
      const ar = anchor.getBoundingClientRect();
      const pad = 8, gap = 6;
      const maxH = Math.max(80, Math.min(320, edge - pr.top - gap - pad));
      const top = Math.max(pr.top + pad, edge - gap - maxH);
      const left = Math.max(pr.left + pad, Math.min(ar.left, pr.right - pad - 360));
      const width = Math.max(220, Math.min(360, pr.right - pr.left - 2 * pad));
      style = 'position:fixed;left:' + Math.round(left) + 'px;top:' + Math.round(top)
        + 'px;width:' + Math.round(width) + 'px;max-height:' + Math.round(maxH) + 'px;';
    }
    return html`
      <div id="optsBox" key=${S.mode} style=${style}>
        <div class="opts-grid">${OPTS[S.mode].filter((o) => o.type !== 'check' && !(S.mode === 'new' && o.k === 'project')).map((o, idx) => html`<${OptField} key=${'g' + idx} o=${o} />`)}</div>
        ${OPTS[S.mode].some((o) => o.type === 'check') ? html`<div class="opts-checks">${OPTS[S.mode].filter((o) => o.type === 'check').map((o, idx) => html`<${OptField} key=${'c' + idx} o=${o} />`)}</div>` : null}
      </div>`;
  })();
  // The mode menu must live outside #composer's stacking context (z-index 3)
  // or its own z-index 230 is trapped and #optsBox (z-index 210, a composer
  // sibling) paints over it and intercepts clicks on the menu items.
  const modeMenu = !menuOpen ? null : (() => {
    let style = '';
    const pill = document.getElementById('modePill');
    if (pill) {
      const r = pill.getBoundingClientRect();
      style = 'position:fixed;left:' + Math.round(r.left) + 'px;bottom:'
        + Math.round(window.innerHeight - r.top + 6) + 'px;';
    }
    return html`
      <div id="modeMenu" role="menu" aria-label=${PDC.t('gui.mode.menu_aria', null, 'Chat mode')} style=${style}>
        ${MODE_ORDER.map((k) => html`
          <button key=${k} type="button" role="menuitemradio" aria-checked=${k === S.mode ? 'true' : 'false'}
                  class=${'mode-item' + (k === S.mode ? ' on' : '')}
                  title=${PDC.t('gui.mode.' + k + '.title', null, MODES[k].title)}
                  onClick=${() => { setMenuOpen(false); setMode(k); }}>
            <span class="mode-item-glyph" aria-hidden="true">${MODES[k].glyph}</span>
            <span class="mode-item-text"><b>${PDC.t('gui.mode.' + k + '.label', null, MODES[k].label)}</b>
              <span class="muted small-text">${PDC.t('gui.mode.' + k + '.desc', null, MODES[k].desc)}</span></span>
          </button>`)}
      </div>`;
  })();
  // The Power Options grid renders here, above the composer's stacking
  // context, anchored over the mode bar like the options popover — the
  // collapsed trigger in #modeBar never consumes composer height.
  const powerBox = !S.ui.powerOpen ? null : (() => {
    let style = '';
    const panel = document.getElementById('chatPanel');
    const trig = document.getElementById('powerOptions');
    if (panel && trig) {
      const pr = panel.getBoundingClientRect();
      const tr = trig.getBoundingClientRect();
      const pad = 8, gap = 6;
      const maxH = Math.max(80, Math.min(340, tr.top - pr.top - gap - pad));
      const width = Math.max(280, Math.min(680, pr.right - pr.left - 2 * pad));
      const left = Math.max(pr.left + pad, Math.min(tr.left, pr.right - pad - width));
      style = 'position:fixed;left:' + Math.round(left) + 'px;bottom:'
        + Math.round(window.innerHeight - tr.top + 6) + 'px;width:' + Math.round(width)
        + 'px;max-height:' + Math.round(maxH) + 'px;';
    }
    return html`<div id="powerBox" class="power-pop" style=${style}><${PowerGrid} /></div>`;
  })();
  return [
    html`
    <div id="composer"
         ondragenter=${(e) => { e.preventDefault(); dragDepthRef.current += 1; e.currentTarget.classList.add('drop'); }}
         ondragover=${(e) => { e.preventDefault(); }}
         ondragleave=${(e) => {
           dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
           if (dragDepthRef.current === 0) e.currentTarget.classList.remove('drop');
         }}
         ondrop=${(e) => {
           e.preventDefault();
           dragDepthRef.current = 0;
           e.currentTarget.classList.remove('drop');
           if (e.dataTransfer && e.dataTransfer.files.length) attachFiles(e.dataTransfer.files);
         }}>
      <div class="composer-resizer"
           title="Drag to resize composer (double-click to toggle expand/compact)"
           onMousedown=${dragComposer} onDblclick=${toggleComposer}></div>
      <${RunControls} key=${jChat?.id || 0} turn=${jChat && jChat.id} />
      <div class="composer-scroll">
      <${PromptQueueDrawer} />
      ${S.btw.open ? html`<${BtwOverlay} />` : null}
      ${S.ui.modeConfirm ? html`
        <div id="modeConfirm" role="alertdialog" aria-label=${PDC.t('gui.mode_confirm.title', null, 'Run as a single-pass Task instead?')}>
          <b>${PDC.t('gui.mode_confirm.title', null, 'Run as a single-pass Task instead?')}</b>
          <span class="muted">${PDC.t('gui.mode_confirm.desc', null, 'Task mode applies all clauses in one fast pass without creating a 7-step PLAN.md.')}${S.ui.modeConfirm.reason ? ' ' + S.ui.modeConfirm.reason : ''}</span>
          <span class="modeConfirmBtns">
            <button class="small primary" onClick=${runAsTaskFromConfirm}>${PDC.t('gui.mode_confirm.run_task', null, 'Run as Task (Recommended)')}</button>
            <button class="small" onClick=${runAutoAnyway}>${PDC.t('gui.mode_confirm.run_auto', null, 'Run Auto Anyway')}</button>
          </span>
        </div>` : (nudge ? html`
        <div id="modeNudge" role="status">
          <span>\uD83D\uDCA1 ${PDC.t('gui.mode_nudge.text', null, 'Looks like a single-pass edit \u2014')}</span>
          <button class="small primary" onClick=${switchToTaskMode}>${PDC.t('gui.mode_nudge.switch', null, 'Switch to Task mode (Recommended)')}</button>
          <button class="small ghost" title=${PDC.t('gui.mode_nudge.keep_title', null, 'Keep Auto mode for this prompt')}
                  onClick=${() => { S.ui.autoAck = autoText; emit(); }}>${PDC.t('gui.mode_nudge.continue', null, 'Continue with Auto')}</button>
        </div>` : null)}
      <${RateLimitCard} />
      <${RunPreflightCard} />
      <div id="modeBar">
        <div id="intentBar" role="group"
             aria-label=${PDC.t('gui.intent.aria', null, 'Composer intent')}>
          <button type="button" id="intentBuild"
                  class=${'intent-btn' + (composerIntent() === 'build' ? ' on' : '')}
                  aria-pressed=${composerIntent() === 'build' ? 'true' : 'false'}
                  title=${PDC.t('gui.intent.build.title', null, 'Smart default: questions get read-only answers; change requests apply and verify edits (the router picks the handling per message).')}
                  onClick=${() => { if (S.mode !== 'auto-route') setMode('auto-route'); }}>
            ${PDC.t('gui.intent.build.label', null, 'Build / Edit')}
          </button>
          <button type="button" id="intentPlan"
                  class=${'intent-btn' + (composerIntent() === 'plan' ? ' on' : '')}
                  aria-pressed=${composerIntent() === 'plan' ? 'true' : 'false'}
                  title=${PDC.t('gui.intent.plan.title', null, 'Strictly read-only: answers questions and drafts plans \u2014 no files are written and nothing is applied.')}
                  onClick=${() => { if (S.mode !== 'explain') setMode('explain'); }}>
            ${PDC.t('gui.intent.plan.label', null, 'Plan / Ask')}
          </button>
        </div>
        ${loopPill(s, S.loop)}
        <button id="modePill" type="button" class=${'mode-pill' + (menuOpen ? ' open' : '')}
                aria-haspopup="menu" aria-expanded=${menuOpen ? 'true' : 'false'}
                aria-label=${PDC.t('gui.mode.pill_aria', null, 'Chat mode: ' + (S.mode === 'new' ? 'New Project' : (MODES[S.mode] || m).label) + '. Change mode')}
                title=${PDC.t('gui.mode.pill_title', null, 'Choose how your message is handled')}
                onClick=${() => setMenuOpen(!menuOpen)}>
          <span class="mode-pill-glyph" aria-hidden="true">${m.glyph || ''}</span>
          <b>${S.mode === 'new' ? PDC.t('gui.mode.new.label', null, 'New Project') : PDC.t('gui.mode.' + S.mode + '.label', null, m.label)}</b>
          <span aria-hidden="true">\u25BE</span>
        </button>
        <${PowerOptionsDrawer} />
      </div>
      <p id="modeHint">
        ${!s.root && (S.mode === 'task' || S.mode === 'auto' || S.mode === 'plan') ? PDC.t('gui.composer.open_project_first', null, 'Open a project first. ') : null}
        ${!s.root && (S.mode === 'explain' || S.mode === 'auto-route')
          ? html`${PDC.t('gui.composer.scratchpad_prefix', null, 'Workspace: ')}<b>${PDC.t('gui.composer.scratchpad_name', null, 'Scratchpad (no project open)')}</b> \u2014 ${PDC.t('gui.composer.scratchpad_runs_on', null, 'answers run on ')}<b>${s.model || PDC.t('gui.composer.selected_profile', null, 'the selected profile')}</b>. `
          : null}
        ${!s.root && S.mode === 'new' ? PDC.t('gui.composer.new_becomes_ws', null, 'The new project becomes your workspace when it is created. ') : null}
        ${needIndex
          ? html`${PDC.t('gui.composer.no_index_yet', null, 'No index yet \u2014 build one to start:')}
              <button class="small primary" disabled=${!!j} onClick=${() => buildIndex(false)}>${PDC.t('gui.composer.quick_index', null, 'Quick (no summaries)')}</button>
              <button class="small" disabled=${!!j} onClick=${() => confirmAiSummaries()}>${PDC.t('gui.composer.ai_summaries', null, 'AI summaries\u2026')}</button>`
          : PDC.t('gui.mode.' + S.mode + '.hint', null, m.hint)}
      </p>
      ${S.ui.storageDenied ? html`
        <div id="storageDeniedNotice" class="note-box small-text" role="status">
          ${PDC.t('gui.composer.storage_denied', null,
            PDC.lang === 'es'
              ? 'El almacenamiento del navegador est\u00e1 desactivado \u2014 los borradores y opciones funcionan solo en memoria y no persistir\u00e1n al recargar.'
              : 'Browser storage is disabled \u2014 drafts and options work in memory for this tab only and will not persist after reload.')}
        </div>` : null}
      ${S.ui.steerFailure ? html`
        <div id="steerRetryBar" class="note-box small-text row" role="alert">
          <span class="grow">${S.ui.steerFailure.detail || (PDC.lang === 'es' ? 'No se entreg\u00f3 la nota.' : 'Steering note was not delivered.')}</span>
          <button type="button" class="small primary" disabled=${!!S.ui.steeringBusy} onClick=${retrySteer}>
            ${S.ui.steerFailure.jobEnded
              ? (PDC.lang === 'es' ? 'Enviar ahora' : 'Send now')
              : (PDC.lang === 'es' ? 'Reintentar' : 'Retry')}</button>
          <button type="button" class="ghost small" onClick=${() => { S.ui.steerFailure = null; emit(); }}>\u2715</button>
        </div>` : null}
      ${S.ui.cancelledAttachNotice ? html`
        <div id="attachCancelledNotice" class="note-box small-text row" role="status">
          <span class="grow">${S.ui.cancelledAttachNotice}</span>
          <button type="button" class="ghost small" onClick=${consumeCancelledAttachNotice}>\u2715</button>
        </div>` : null}
      ${planning ? html`<p id="planHint" title=${PDC.t('gui.plan_hint', null, PLAN_HINT)}>${PDC.t('gui.plan_hint', null, PLAN_HINT)}</p>` : null}
      ${S.mode === 'new' ? html`<div id="newProjectRow">
        <label for="newProjectPath">${PDC.t('gui.composer.new_dir_label', null, 'Target directory for new project')}</label>
        <input id="newProjectPath" type="text" spellcheck="false" autocomplete="off"
               defaultValue=${opt('new', 'project')}
               placeholder=${s.suggested_new_project || '/path/to/new-project'}
               oninput=${(e) => { S.opts.new.project = e.target.value; saveOpts(); }} />
        <button class="small" onClick=${() => PDC.browse({
          title: PDC.t('gui.composer.new_dir_title', null, 'Choose the parent folder for the new project'),
          files: false, pickLabel: PDC.t('gui.composer.use_folder', null, 'Use this folder'),
          start: S.status.root || '',
          onPick: (p) => {
            const current = String(opt('new', 'project') || '').trim();
            const name = (current.split(/[\\/]/).filter(Boolean).pop()) || 'my-project';
            const target = p.replace(/[\\/]$/, '') + '/' + name;
            S.opts.new.project = target;
            const el = $('newProjectPath');
            if (el) el.value = target;
            saveOpts();
          } })}>${PDC.t('gui.browse', null, 'Browse\u2026')}</button>
      </div>` : null}
      <div id="attachRow">
        ${S.attachments.map((a, i) => a && a.kind === 'image' ? html`
          <span key=${a._seq || i} class="attach attach-img">
            ${a._pending
              ? html`<span class="muted small-text">\u23F3</span>`
              : html`<img class="attach-thumb" src=${a.data_url || a.thumb || (a.data_b64 ? 'data:' + (a.mime || 'image/png') + ';base64,' + a.data_b64 : '')} alt=${a.name || 'image'} />`}
            <span class="attach-name">${a.name}${a._pending ? ' \u2026' : ''}</span>
            <button title=${PDC.t('gui.attach.remove', null, 'remove')} onClick=${() => {
              if (a && a._seq) unregisterPendingAttach(a._seq);
              S.attachments.splice(i, 1);
              emit();
            }}>\u2715</button>
          </span>` : html`
          <span key=${a._seq || i} class="attach">\uD83D\uDCCE ${a.name} \u00B7 ${a._pending ? '\u2026' : PDC.fmtInt((a.text || '').length) + ' chars'}
            <button title=${PDC.t('gui.attach.remove', null, 'remove')} onClick=${() => {
              if (a && a._seq) unregisterPendingAttach(a._seq);
              S.attachments.splice(i, 1);
              emit();
            }}>\u2715</button>
          </span>`)}
      </div>
      ${(() => {
        const preview = composeTextPreview(S.drafts[S.mode] || '', S.attachments);
        if (preview.totalChars <= MAX_COMPOSE_TEXT_CHARS) return null;
        return html`
          <div id="attachLimitWarn" class="note-box small-text" role="status">
            ${PDC.lang === 'es'
              ? '\u26A0 La entrada combinada (' + PDC.fmtInt(preview.totalChars) + ' chars) supera el l\u00edmite de 60.000 chars: se pedir\u00e1 confirmaci\u00f3n antes de enviar.'
              : '\u26A0 Combined input (' + PDC.fmtInt(preview.totalChars) + ' chars) exceeds the 60,000-char limit \u2014 confirmation or narrowing will be required before sending.'}
          </div>`;
      })()}
      ${S.pinned.length ? html`
        <div id="pinnedRow" title="Explicit context pinned for this session (also sent as request pins)">
          <span class="pinned-title">\uD83D\uDCCC Pinned</span>
          ${S.pinned.map((p, i) => html`
            <span key=${'p' + i} class=${'pin ' + (p.kind === 'symbol' ? 'symbol' : 'file')}
                  title=${p.detail || p.label}>
              ${p.kind === 'symbol' ? '\u0192' : '\u25A4'} ${p.label}
              <button title="unpin" onClick=${() => removePinned(i)}>\u2715</button>
            </span>`)}
          <button class="pin-clear" title="unpin everything" onClick=${clearPinned}>clear</button>
        </div>` : null}
      <textarea id="input" rows="3" spellcheck="true" ref=${taRef}
                onselect=${rememberEditor} onkeyup=${rememberEditor} onfocus=${rememberEditor}
                placeholder=${jChat ? (steerable ? PDC.t('gui.composer.steer_ph', null, 'Type a note to steer the model (Enter)\u2026') : PDC.t('gui.composer.queue_ph', null, 'Type a follow-up to queue (Enter)\u2026')) : PDC.t('gui.mode.' + S.mode + '.ph', null, m.ph)}
                disabled=${!!(jChat && jChat.cancelled && !forceStopReady)}
                onpaste=${handlePromptPaste}
                oncompositionstart=${() => { composingRef.current = true; }}
                oncompositionend=${() => { composingRef.current = false; }}
                oninput=${(e) => {
                  histRef.current.index = -1;
                  S.drafts[S.mode] = e.target.value;
                  rememberEditor(e);
                  if (S.ui && S.ui.delegationPreflight) S.ui.delegationPreflight = null;
                  writeDraft(e.target.value);       // F5 must not lose it
                  scheduleModeCheck(e.target.value);
                  requestContextSuggest(e.target.value, e.target.selectionStart);
                  requestSlashSuggest(e.target.value, e.target.selectionStart);
                  const rb = $('refineBtn');
                  if (rb) rb.disabled = S.ui.refining || !e.target.value.trim(); }}
                onclick=${(e) => {
                  rememberEditor(e);
                  requestContextSuggest(e.target.value, e.target.selectionStart);
                  requestSlashSuggest(e.target.value, e.target.selectionStart);
                }}
                onblur=${(e) => {
                  rememberEditor(e);
                  setTimeout(() => { if (S.ui.suggest) clearContextSuggest(); if (S.ui.slashSuggest) clearSlashSuggest(); }, 180);
                }}
                onkeydown=${(e) => {
                  // W011: commit IME composition before any autocomplete/submit key handling.
                  const isIme = !!(e.isComposing || (e.nativeEvent && e.nativeEvent.isComposing) || e.keyCode === 229 || composingRef.current);
                  if (isIme) { if (e.key === 'Escape') e.stopPropagation(); return; }
                  const sg = S.ui.suggest;
                  if (sg && sg.items.length) {
                    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                      e.preventDefault();
                      const n = sg.items.length;
                      sg.index = (sg.index + (e.key === 'ArrowDown' ? 1 : n - 1)) % n;
                      emit();
                      return;
                    }
                    if (e.key === 'Enter' || e.key === 'Tab') {
                      e.preventDefault();
                      insertPinned(sg.items[sg.index] || sg.items[0]);
                      return;
                    }
                  }
                  const sl = S.ui.slashSuggest;
                  if (sl && sl.items.length) {
                    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                      e.preventDefault();
                      const n = sl.items.length;
                      sl.index = (sl.index + (e.key === 'ArrowDown' ? 1 : n - 1)) % n;
                      emit();
                      return;
                    }
                    if (e.key === 'Enter' || e.key === 'Tab') {
                      e.preventDefault();
                      insertSlashCommand(sl.items[sl.index] || sl.items[0]);
                      return;
                    }
                  }
                  if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
                    const ta = e.currentTarget;
                    const pos = ta.selectionStart;
                    if (pos === ta.selectionEnd) {
                      const hist = [];
                      for (let i = 0; i < (S.msgs || []).length; i += 1) {
                        const msg = S.msgs[i];
                        if (msg && msg.role === 'user' && msg.kind !== 'steer') {
                          const txt = String(msg.text || '').trim();
                          if (txt && hist[hist.length - 1] !== txt) hist.push(txt);
                        }
                      }
                      const hs = histRef.current;
                      if (e.key === 'ArrowUp' && hist.length && ta.value.slice(0, pos).indexOf('\n') < 0) {
                        e.preventDefault();
                        if (hs.index < 0) { hs.savedDraft = ta.value; hs.index = hist.length - 1; }
                        else if (hs.index > 0) hs.index -= 1;
                        ta.value = hist[hs.index];
                        S.drafts[S.mode] = ta.value;
                        writeDraft(ta.value);
                        return;
                      }
                      if (e.key === 'ArrowDown' && hs.index >= 0 && ta.value.slice(pos).indexOf('\n') < 0) {
                        e.preventDefault();
                        if (hs.index < hist.length - 1) { hs.index += 1; ta.value = hist[hs.index]; }
                        else { hs.index = -1; ta.value = hs.savedDraft; }
                        S.drafts[S.mode] = ta.value;
                        writeDraft(ta.value);
                        return;
                      }
                    }
                  }
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault(); clearContextSuggest();
                    histRef.current.index = -1;
                    if (handleSideCommand(e.currentTarget.value)) return;
                    // Read the live job at event time (not the render closure) so
                    // allow_steering/kind changes after a refresh are honored.
                    const curJob = job();
                    const curBoot = isInternalBootJob(curJob);
                    const curSteerable = !!(curJob && curJob.kind === 'task' && S.status && S.status.allow_steering);
                    if (curBoot) {
                      // Project still opening: nothing to queue or submit yet — stay calm, no toast.
                    }
                    else if (curJob && !curSteerable) queuePrompt();
                    else submitComposer();
                  }
                }} />
      </div>
      <div id="composerBtns">
        <div class="composer-tools" onfocusin=${revealComposerTool}>
        <button id="btwBtn" class="small btw-btn" aria-expanded=${S.btw.open ? 'true' : 'false'}
                title="Ask a side question that never touches this chat (/btw QUESTION)"
                onClick=${btwToggle}>/btw${S.btw.unread ? html`<span class="btw-dot" role="img" aria-label="new /btw answer"></span>` : null}</button>
        <button id="helpBtn" class="small help-btn" aria-haspopup="dialog" aria-expanded=${S.howDrawer.open ? 'true' : 'false'}
                title=${PDC.t('gui.help.button_title', null, 'Ask how to use pedacito (/how QUESTION). Answers stay out of this chat thread.')}
                onClick=${helpToggle}>? ${PDC.t('gui.help.button', null, 'Help')}</button>
        <${VoiceMic} />
        <button id="attachBtn" title=${PDC.t('gui.composer.attach_title', null, 'Attach text files or images (or drag/paste here)')}
                disabled=${!!jChat} onClick=${() => $('filePick').click()}>\uD83D\uDCCE ${PDC.t('gui.composer.attach', null, 'Attach')}</button>
        ${hasImageProfile ? html`
          <button id="imageGenBtn" class="ghost"
                  title=${PDC.t('gui.composer.image_title', null, 'Generate an image')}
                  onClick=${imageGenDialog}>\uD83C\uDFA8</button>` : null}
        <button id="optsBtn" class="ghost" hidden=${!OPTS[S.mode].length}
                onClick=${() => { S.ui.optsOpen = !S.ui.optsOpen; emit(); }}>${PDC.t('gui.composer.options', null, 'Options')} \u25BE</button>
        <button id="refineBtn" class="ghost${S.ui.refining ? ' busy' : ''}"
                title=${PDC.t('gui.composer.refine_title', null, 'expand this brief into a full spec with interface contracts (one architect call)')}
                disabled=${bootJob || !!jChat || S.ui.refining || !(S.drafts[S.mode] || '').trim()}
                onClick=${refinePrompt}>${S.ui.refining ? '\u2726 ' + PDC.t('gui.composer.refining', null, 'Refining\u2026') : '\u2726 ' + PDC.t('gui.composer.refine', null, 'Refine Prompt')}</button>
        <button id="undoRefineBtn" class="ghost" hidden=${S.ui.previousPrompt == null}
                title=${PDC.t('gui.composer.undo_refine_title', null, 'restore the prompt as it was before refining')}
                onClick=${undoRefine}>\u21B6 ${PDC.t('gui.composer.undo_refine', null, 'Undo Refine')}</button>
        <span class="grow muted small-text" id="sendHint">${steerable ? PDC.t('gui.composer.steer_hint', null, 'delivered at the next lookup step') : ''}</span>
        </div>
        ${steerable ? html`<button class="small" disabled=${S.ui.steeringBusy}
              onClick=${() => send()}>Steer now</button>` : null}
        ${jChat ? html`<button id="queueBtn" class="ghost"
              title=${PDC.t('gui.queue.queue_title', null, 'queue this follow-up prompt to run after the current job finishes')}
              disabled=${!!(jChat && jChat.cancelled && !forceStopReady)}
              onClick=${queuePrompt}>Queue next</button>` : null}
        ${(() => {
          // WP-91101: during an internal boot job the send button stays a calm,
          // disabled Send — it must never render the chat-run Stop/danger state.
          const preflightBusy = !jChat && !!S.ui.preflightBusy;
          const sendSem = jChat ? stopButtonLabel(jChat, forceStopReady)
            : preflightBusy ? PDC.t('gui.composer.sending', null, 'Sending\u2026')
            : (S.mode === 'auto' ? (opt('auto', 'plan_only') ? PDC.t('gui.composer.plan_only', null, 'Plan only') : PDC.t('gui.mode.auto.send', null, 'Apply & run')) : PDC.t('gui.mode.' + S.mode + '.send', null, m.send));
          const usePicard = !jChat && !preflightBusy;
          const sendLabel = usePicard ? PDC.picardText(sendSem) : sendSem;
          const sendTitle = bootJob
            ? PDC.t('gui.project_opening.send_title', null, 'Project is opening\u2026')
            : jChat ? stopButtonTitle(jChat, forceStopReady) : (usePicard ? PDC.picardTitle(sendSem) : '');
          const sendClass = (jChat ? 'danger' : 'primary') + (preflightBusy ? ' busy' : '');
          return html`<button id="sendBtn" key=${jChat ? 'stop-' + jChat.id : 'send'} class=${sendClass}
                  title=${sendTitle || null}
                  aria-busy=${preflightBusy ? 'true' : null}
                  disabled=${preflightBusy || bootJob || !!(jChat && jChat.cancelled && !forceStopReady)}
                  onClick=${() => { if (jChat) stop(forceStopReady); else submitComposer(); }}>
            ${sendLabel}
          </button>`;
        })()}
        <input type="file" id="filePick" multiple hidden
               onchange=${(e) => { attachFiles(e.target.files); e.target.value = ''; }} />
      </div>
      </div>`,
    ctxMenu,
    slashMenu,
    optsBox,
    modeMenu,
    powerBox,
  ];
}


function OptField(props) {
  const o = props.o, mode = S.mode;
  const val = opt(mode, o.k);
  const set = useCallback((v) => { S.opts[mode][o.k] = v; saveOpts(); emit(); }, [o.k, mode]);
  let el;
  if (o.k === 'execution_mode') {
    // WP-9801: execution-loop override for this run. `auto` keeps the
    // deterministic selector; a named loop is an explicit manual override
    // that always wins over the auto pick.
    const choices = (o.opts || []).length ? o.opts : [['auto', 'auto']];
    el = html`<select value=${val == null || val === '' ? 'auto' : val} title=${PDC.t('gui.loop.composer_title', null, 'Execution loop for this run: Auto picks deterministically from the measured model, context and task; a named loop is an explicit override that wins over Auto.')} onchange=${(e) => set(e.target.value)}>
      ${choices.map((x) => html`<option key=${x[0]} value=${x[0]}>${PDC.t('gui.loop.mode.' + x[0], null, x[1] || x[0])}</option>`)}
    </select>`;
  } else if (o.k === 'architect_provider') {
    // Hybrid Stage-1 planner: exclude image-only models and group Local / Hosted consistently.
    const s = S.status || {};
    const org = PDC.organizeProfiles ? PDC.organizeProfiles(s) : { groups: { local: [], hosted: [], image: [] } };
    const models = s.profile_models || {};
    const cur = val || s.architect_provider || '';
    const renderOpt = (n, isHosted) => html`<option key=${n} value=${n}>${n + (models[n] ? ' \u00b7 ' + models[n] : '') + (isHosted ? ' [hosted]' : '')}</option>`;
    el = html`<select value=${cur} onchange=${(e) => set(e.target.value)}>
      <option value="">None (single-model runs)</option>
      ${org.groups.local.length ? html`<optgroup label=${PDC.t('settings.profiles.group.local', null, 'Local')}>
        ${org.groups.local.map((n) => renderOpt(n, false))}
      </optgroup>` : null}
      ${org.groups.hosted.length ? html`<optgroup label=${PDC.t('settings.profiles.group.hosted', null, 'Hosted')}>
        ${org.groups.hosted.map((n) => renderOpt(n, true))}
      </optgroup>` : null}
    </select>`;
  } else if (o.type === 'select') {
    el = html`<select value=${val} onchange=${(e) => set(e.target.value)}>
      ${o.opts.map((x) => html`<option key=${x[0]} value=${x[0]}>${x[1]}</option>`)}
    </select>`;
  } else if (o.type === 'check') {
    return html`<label class="chk" title=${o.k === 'plan_only' ? PLAN_HINT : null}><input type="checkbox" checked=${!!val}
                   onchange=${(e) => set(e.target.checked)} />${o.label}</label>`;
  } else if (o.type === 'number') {
    el = html`<input type="number" min="0" defaultValue=${String(val == null ? '' : val)}
              oninput=${(e) => set(e.target.value)} />`;
  } else {
    el = html`<input type="text" defaultValue=${String(val == null ? '' : val)} placeholder=${o.ph || ''}
              spellcheck="false" oninput=${(e) => set(e.target.value)} />`;
    if (o.browse) {
      el = html`<div class="row" style="flex-wrap:nowrap">
        <div class="grow">${el}</div>
        <button class="small" onClick=${() => PDC.browse({
          title: o.browse === 'file' ? 'Choose a plan file' : 'Choose the parent folder',
          files: o.browse === 'file', pickLabel: 'Use this folder', start: S.status.root || '',
          onPick: (p) => {
            if (o.browse === 'dir') {
              const name = (String(S.opts[mode][o.k] || '').split(/[\\/]/).pop()) || 'my-project';
              p = p.replace(/[\\/]$/, '') + '/' + name;
            }
            set(p);
          } })}>Browse\u2026</button>
      </div>`;
    }
  }
  return html`
    <label class=${'f' + (o.span2 ? ' span2' : '')}>${o.label}
      ${el}
      ${o.note && mode === 'task' && (S.opts.task || {}).write === 'review' ? html`<span class="muted">${o.note}</span>` : null}
    </label>`;
}


// WP-91000 Slice 1B: soft (autoSetup) modal chrome. The first-run setup modal
// is intentionally non-blocking (syncModalChrome leaves the shell interactive
// for autoSetup modals), but the shared `body.modal-open #shell` CSS still
// sets pointer-events: none over the whole composer, so on a fresh new chat
// tab with default config the Send click went dead behind the backdrop (and
// the composer could not be clicked into focus, so Enter died with it). Keep
// the dialog box clickable, let the backdrop swallow nothing, and re-enable
// the shell while the soft modal is up (`restoreSoftModalChrome` undoes it).
function applySoftModalChrome(overlay, box) {
  overlay.style.pointerEvents = 'none';
  box.style.pointerEvents = 'auto';
  document.getElementById('shell')?.style.setProperty('pointer-events', 'auto');
}

function restoreSoftModalChrome(isLastSoft) {
  if (!isLastSoft) return;
  document.getElementById('shell')?.style.setProperty('pointer-events', '');
}

// WP-91000 Slice 1B: visible calibration progress during the ~65-79s first-use
// waits. The backend already streams {phase, step, total, message, percent,
// profile, done} on the calibrate job (modelcard's shared contract); the chat
// header shows it so the wait is never a silent hang.
function calibrationStepLabel(job) {
  const p = job && job.progress;
  if (!p || typeof p !== 'object' || Array.isArray(p)) return '';
  const step = parseInt(p.step, 10) || 0;
  const total = parseInt(p.total, 10) || 0;
  const pct = Number(p.percent);
  const parts = [];
  if (Number.isFinite(pct) && pct > 0) parts.push(Math.min(100, Math.round(pct)) + '%');
  if (step > 0) {
    parts.push(PDC.t('gui.calibration.step_of', { step: step, total: total },
      'step ' + step + (total > 0 ? '/' + total : '')));
  }
  const msg = String(p.message || p.phase || '').trim();
  if (msg) parts.push(msg);
  return parts.length ? ' \u2014 ' + parts.join(' \u00b7 ') : '';
}

export { inputEl, stick, MAX_COMPOSE_TEXT_CHARS, MAX_GUI_BODY_BYTES, MAX_IMAGE_ATTACH_BYTES, MAX_IMAGE_ATTACHMENTS, ALLOWED_IMAGE_MIMES, inferImageMime, makeImageThumb, attachFiles, handlePromptPaste, MessageList, Hello, MessageView, UserMsg, AssistantMsg, FoldMsg, SystemMsg, confirmAiSummaries, QuestionCard, ReviewCard, HandoffButtons, SubagentTree, RunPreflightCard, submitComposer, sessionsTree, sessionsHandoff, refinePrompt, undoRefine, toggleCreative, ctxSuggestTimer, contextMention, clearContextSuggest, requestContextSuggest, insertPinned, removePinned, clearPinned, openRulesDialog, Composer, OptField, looksLikeScratchpadEdit, askScratchpadProjectChoice, composeTextPreview, askTruncatedInputDecision, profileSupportsVision, wireAttachmentItem, estimateJsonBytes, hasRedactedPlaceholder, restoreRedactedQueueText, splitCommandArguments, expandSlashTemplate, expandCustomSlashCommand, calibrationStepLabel, applySoftModalChrome, restoreSoftModalChrome };
