// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Chat transcript, message cards and the composer.

import { html, useCallback, useEffect, useMemo, useRef, useState } from '../vendor.js';
import { $, MODES, MODE_ORDER, OPTS, PDC, PLAN_HINT, S, add, buildIndex, btwClose, btwToggle, callSettings, composerHeightNow, copyText, dismissUpdateReminder, dragComposer, emit, h, helpToggle, imageGenDialog, isNewerVersion, isReminderDismissed, job, jobActive, md, opt, refreshState, runAsTaskFromConfirm, runAutoAnyway, saveOpts, scheduleModeCheck, send, setAutoRoute, setComposerH, setPostEditVerify, setPromptDraft, setView, stop, stopButtonLabel, switchToTaskMode, toggleComposer, useForceStopReady, writeDraft } from '../app.js';
import { AGENT_ACTIVE, agentsDialog } from './agents.js';
import { decide, reloadReview } from './review.js';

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


function attachFiles(files) {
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
      const reader = new FileReader();
      reader.onload = () => {
        const dataUrl = String(reader.result || '');
        if (!dataUrl.startsWith('data:')) return;
        const comma = dataUrl.indexOf(',');
        const dataB64 = comma >= 0 ? dataUrl.slice(comma + 1) : '';
        const item = {
          kind: 'image',
          name: f.name || ('image.' + (detectedMime.split('/')[1] || 'png')),
          mime: detectedMime,
          data_url: dataUrl,
          data_b64: dataB64,
          bytes: f.size || 0,
          thumb: ''
        };
        S.attachments.push(item);
        emit();
        makeImageThumb(dataUrl, 72).then((thumb) => {
          if (thumb) { item.thumb = thumb; emit(); }
        });
      };
      reader.readAsDataURL(f);
      return;
    }
    if (f.size > 400000) { PDC.toast(f.name + ' is larger than 400 KB.', true); return; }
    f.text().then((t) => {
      if (t.indexOf('\u0000') >= 0) { PDC.toast(f.name + ' looks binary.', true); return; }
      S.attachments.push({ name: f.name, text: t }); emit();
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


function MessageList() {
  const listRef = useRef(null);
  const j = job();
  useEffect(() => {
    const el = listRef.current;
    const want = S.pendingScroll;
    if (el && want && want.sid === S.activeSessionId && S.msgs.length) {
      // A tab switch: put this session's transcript back where it was left.
      S.pendingScroll = null;
      el.scrollTop = want.top;
      stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
    } else if (el && stick.current) el.scrollTop = el.scrollHeight;   // follow, but
  }, [S.msgTick, j && j.id, j && j.live_updated, j && (j.tool_timeline || []).length]); // never hijack
  const onscroll = () => {
    const el = listRef.current;
    stick.current = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 90;
  };
  const msgs = S.msgs;
  return html`
    <div id="messages" ref=${listRef} onscroll=${onscroll}>
      ${!msgs.length && !j ? html`<${Hello}/>` : null}
      ${msgs.map((m) => html`<${MessageView} key=${m.id} m=${m}/>`)}
      <${LiveInlineActivity} />
    </div>`;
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
        <li><b>Ask</b> answers questions, read-only.</li>
        <li><b>Task/Edit</b> changes code and stages the diff beside the chat.</li>
        <li><b>Auto</b> plans a goal and works through the checklist.</li>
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
    copyText(String(text || ''));
    setCopied(true);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setCopied(false), 1400);
  };
  return html`<button type="button" class="ghost small msg-copy-btn"
    title=${PDC.t('gui.msg.copy_title', null, 'Copy message text')}
    onClick=${onCopy}>${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}</button>`;
}

function MessageView(props) {             // pure router: hooks live in the leaves
  const m = props.m;
  if (m.role === 'user') return html`<${UserMsg} m=${m} />`;
  if (m.role === 'assistant') return html`<${AssistantMsg} m=${m} />`;
  if (m.role === 'stream' || m.role === 'activity') return html`<${FoldMsg} m=${m} />`;
  if (m.role === 'question') return html`<div class=${'msg question'}><${QuestionCard} m=${m} /></div>`;
  if (m.role === 'review') return html`<div class=${'msg review'}><${ReviewCard} m=${m} /></div>`;
  if (m.role === 'error') return html`<div class="msg error"><div class="bubble">${m.text}<div class="msg-tools"><${MsgCopyButton} text=${m.text} /></div></div></div>`;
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
  useEffect(() => {
    if (live && preRef.current) preRef.current.scrollTop = preRef.current.scrollHeight;
  }, [live, raw.length]);
  return html`
    <details class=${'inline-reason' + (live ? ' live' : '')} open=${!!live}>
      <summary>
        <span class="ir-badge">${live ? PDC.t('gui.reason.live', null, 'Thinking\u2026') : PDC.t('gui.reason.label', null, 'Reasoning')}</span>
        <span class="muted small-text">
          ~${PDC.fmtInt(estTokens)} ${PDC.t('gui.reason.tokens', null, 'tok')} \u00B7 ${PDC.fmtInt(raw.length)} ${PDC.t('gui.reason.chars', null, 'chars')}${dur ? ' \u00B7 ' + dur : ''}
        </span>
      </summary>
      <pre class="ir-body" ref=${preRef}>${raw}</pre>
    </details>`;
}

function ToolTimelineCard({ item }) {
  const [copied, setCopied] = useState(false);
  const st = String(item.status || (item.ok === false ? 'error' : item.ok === true ? 'ok' : 'running'));
  const dur = fmtDurationMs(item.duration_ms);
  const hasOut = !!(item.output_preview || item.exit_code != null);
  const onCopy = (e) => {
    e.stopPropagation();
    const text = [item.tool, item.args_preview, item.output_preview].filter(Boolean).join('\n');
    copyText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1300);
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
      ${item.output_preview ? html`<pre class="itc-out">${item.output_preview}</pre>`
        : (st === 'running' ? html`<div class="muted small-text itc-empty">${PDC.t('gui.tool.running', null, 'Running\u2026')}</div>` : null)}
    </details>`;
}

function ToolTimelineList({ items }) {
  if (!items || !items.length) return null;
  return html`
    <div class="inline-tool-list" role="region" aria-label=${PDC.t('gui.tool.timeline', null, 'Tool calls')}>
      ${items.map((item, idx) => html`<${ToolTimelineCard} key=${item.id || idx} item=${item} />`)}
    </div>`;
}

function SubagentTree({ items, liveAgents }) {
  const jobSubs = Array.isArray(items) ? items : [];
  const bgAgents = Array.isArray(liveAgents) ? liveAgents : [];
  if (!jobSubs.length && !bgAgents.length) return null;
  const cancelDaemon = (sid) => {
    PDC.api('/api/agents/' + encodeURIComponent(sid) + '/cancel', {}).then((j) => {
      if (j && j.ok) PDC.toast(PDC.t('gui.agents.cancelled', null, 'Cancel requested.'));
      else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true);
      refreshState();
    });
  };
  return html`
    <div class="inline-subagent-tree" role="region" aria-label=${PDC.t('gui.subagent.tree', null, 'Subagents & Background Jobs')}>
      <div class="ist-head">
        <b>${PDC.t('gui.subagent.tree', null, 'Subagents & Background Jobs')}</b>
        <span class="muted small-text grow">(${jobSubs.length + bgAgents.length})</span>
        <button type="button" class="ghost small" onClick=${() => agentsDialog()}>${PDC.t('gui.agents.inspect', null, 'Inspect')}</button>
      </div>
      <div class="ist-list">
        ${jobSubs.map((sub, i) => {
          const st = sub.status || 'running';
          return html`<div key=${'sub:' + (sub.session_id || i)} class=${'ist-node st-' + st}>
            <span class="ist-branch" aria-hidden="true">\u251C\u2500</span>
            <span class="tag">${sub.role || 'subagent'}</span>
            <span class="mono small-text ellip grow">${sub.task || sub.session_id || ''}</span>
            <span class=${'itc-pill st-' + (st === 'done' ? 'ok' : st === 'failed' ? 'error' : 'running')}>${st}</span>
            ${sub.error ? html`<span class="muted small-text ellip">${sub.error}</span>` : null}
          </div>`;
        })}
        ${bgAgents.map((ag) => {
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

function LiveInlineActivity() {
  const j = job();
  const liveAgents = S.liveAgents || [];
  if (!j && !liveAgents.length) return null;
  const rText = (j && (j.reasoning_text || j.live_reasoning)) || '';
  const rMs = (j && j.reasoning_ms) || 0;
  const tl = (j && j.tool_timeline) || [];
  const subs = (j && j.subagents) || [];
  if (!rText && !tl.length && !subs.length && !liveAgents.length) return null;
  return html`
    <div class="msg assistant live-inline-card" id="liveInlineCard">
      <div class="bubble">
        <${ReasoningBlock} text=${rText} ms=${rMs} live=${!!(j && j.stream_phase === 'reasoning')} />
        <${ToolTimelineList} items=${tl} />
        <${SubagentTree} items=${subs} liveAgents=${liveAgents} />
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
        ${(m.stats && m.stats.calls) ? html`
          <div class="footer">${m.stats.calls + ' calls \u00B7 ' + PDC.fmtTokens(m.stats.tokens_in) + ' in / ' + PDC.fmtTokens(m.stats.tokens_out) + ' out'
            + (m.stats.cost ? ' \u00B7 $' + Number(m.stats.cost).toFixed(4) : '')
            + (m.stats.seconds ? ' \u00B7 ' + Math.round(m.stats.seconds) + 's' : '')}</div>` : null}
      </div>
    </div>`;
}


function FoldMsg(props) {                 // stream / activity transcripts
  const m = props.m;
  const preRef = useRef(null);
  const scrollRafRef = useRef(0);
  if (m.uiOpen === undefined) m.uiOpen = jobActive(m.job);
  const open = m.uiOpen;
  useEffect(() => {
    if (!open || scrollRafRef.current) return;
    scrollRafRef.current = requestAnimationFrame(() => {
      scrollRafRef.current = 0;
      const el = preRef.current;
      if (el) el.scrollTop = el.scrollHeight;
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
    <div class=${'msg ' + m.role}>
      <details class=${m.role} open=${open} ontoggle=${(e) => { m.uiOpen = e.target.open; }}>
        <summary>${summary}</summary>
        <pre ref=${preRef}>${shownText}</pre>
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
  try { localStorage.setItem('pedacito_creative', S.creative ? '1' : '0'); } catch (e) {}
  emit();
}


let ctxSuggestTimer = 0;


function contextMention(text, caret) {
  const before = String(text || '').slice(0, caret == null ? String(text || '').length : caret);
  const m = before.match(/(^|[\s([{,;:])@([A-Za-z0-9_./:\\-]*)$/);
  if (!m) return null;
  return { query: m[2], start: m.index + m[1].length, end: caret };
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


function insertPinned(item) {
  const ta = inputEl || $('input');
  const st = S.ui.suggest;
  if (!ta || !st) return;
  const text = ta.value || '';
  const token = String(item.insert || ('@' + item.label)) + ' ';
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
                    insert: item.insert, detail: item.detail || '' });
  }
  emit();
}


function removePinned(i) {
  S.pinned.splice(i, 1);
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

function insertSlashCommand(cmd) {
  const ta = inputEl || $('input');
  const st = S.ui.slashSuggest;
  if (!ta || !st || !cmd) return;
  const text = ta.value || '';
  const body = String(cmd.body || cmd.slash || '').trim();
  const after = text.slice(st.end);
  const next = body + (after ? (after.startsWith(' ') ? after : ' ' + after) : ' ');
  ta.value = next;
  const pos = body.length + 1;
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
function queuePrompt() {
  const text = (S.drafts[S.mode] || '').trim();
  if (!text && !S.attachments.length) { PDC.toast(PDC.t('gui.queue.empty', null, 'Type a follow-up prompt first.'), true); return; }
  // Preserve the user's chosen mode verbatim: never coerce New/unknown modes to
  // Task. The server refuses modes it cannot queue (with a visible, recoverable
  // error), and a rejected item stays editable in the composer.
  const mode = MODES[S.mode] ? MODES[S.mode].api : S.mode;
  const pinned = (S.pinned || []).map((p) => p.insert || p.label).filter(Boolean)
    .map((s) => String(s).replace(/^@/, ''));
  const attachments = (S.attachments || []).slice();
  // Preserve every composer option (Plan-only, verification command, limits,
  // creative, pins, attachments) so a queued follow-up keeps user intent.
  const options = {};
  (OPTS[S.mode] || []).forEach((d) => { options[d.k] = opt(S.mode, d.k); });
  if (S.mode === 'plan') { options.plan_only = true; options.apply = false; }
  if (S.mode === 'auto') { options.plan_only = !!options.plan_only; options.apply = !options.plan_only; }
  const profile = S.ui.pendingProfile !== null ? S.ui.pendingProfile : (S.status.profile || '');
  queueEndpoint('enqueue', {
    text: text || '(attached files)',
    mode: mode,
    pinned: pinned,
    attachments: attachments,
    creative: !!S.creative,
    options: options,
    profile: profile,
  }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not queue the prompt.', true); return; }
    S.drafts[S.mode] = '';
    writeDraft('');
    S.attachments = [];
    if (inputEl) inputEl.value = '';
    refreshState();
  });
}
function editQueuedPrompt(item) {
  PDC.prompt(PDC.t('gui.queue.edit_prompt', null, 'Edit queued prompt'), item.text || '').then((text) => {
    if (text == null) return;
    queueEndpoint('edit', { item_id: item.id, text: text }).then((j) => {
      if (!j.ok) PDC.toast(j.detail || 'Could not edit the queued prompt.', true);
      refreshState();
    });
  });
}
function cancelQueuedPrompt(item) {
  queueEndpoint('cancel', { item_id: item.id }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not cancel the queued prompt.', true);
    refreshState();
  });
}
function clearQueuedPrompts() {
  queueEndpoint('clear').then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not clear the queue.', true);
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
        <div key=${q.id || i} class="queue-item">
          <span class="queue-mode">${q.mode || 'task'}</span>
          <span class="queue-text" title=${q.text}>${q.text}</span>
          ${(q.attachments && q.attachments.length) ? html`<span class="muted small-text">\uD83D\uDCCE ${q.attachments.length}</span>` : null}
          <button class="ghost small" title=${PDC.t('gui.queue.edit', null, 'Edit')} onClick=${() => editQueuedPrompt(q)}>${PDC.t('gui.queue.edit', null, 'Edit')}</button>
          <button class="ghost small" title=${PDC.t('gui.queue.cancel', null, 'Cancel')} onClick=${() => cancelQueuedPrompt(q)}>\u00d7</button>
        </div>`)}
    </div>`;
}


// The /btw side-question card: plain text only, collapsible with its close
// button. It sits above the composer and never joins the message list.
function BtwOverlay() {
  const b = S.btw;
  return html`<div id="btwOverlay" class="btw-overlay" role="dialog" aria-label="Side question">
    <div class="btw-head">
      <b>/btw</b>
      <span class="muted small-text">${b.busy ? 'thinking\u2026' : (b.answer && b.answer.model ? b.answer.model : '')}</span>
      <button class="small" title="Close" onClick=${btwClose}>\u00d7</button>
    </div>
    ${b.query ? html`<div class="btw-q"><span class="tag">question</span> ${b.query}</div>` : null}
    ${b.error ? html`<div class="note-box err">${b.error}</div>` : null}
    ${b.answer && !b.busy ? html`<div class="btw-a">${b.answer.answer}</div>` : null}
  </div>`;
}

// Hosted rate-limit pause card: a live countdown to reset_at plus the opt-in
// auto-continue toggle (POST /api/rate-limit/auto-resume). S.rateLimit is set
// by the rate_limit_pause SSE event and cleared by app.js on a new run or a
// session switch. Once reset_at has passed the countdown clamps at 00:00: with
// auto-continue on the card clears itself (the resume path publishes
// rate_limit_resume); with it off the card stays so the toggle can still resume.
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
  const autoResume = !!(rl && rl.auto_resume);
  useEffect(() => {
    if (!rl) return undefined;
    const tick = setInterval(() => {
      if (Date.now() / 1000 >= rl.reset_at) {
        if (rl.auto_resume) {
          if (S.rateLimit === rl) { S.rateLimit = null; emit(); }
          return;
        }
        clearInterval(tick);
        setTick((n) => n + 1);
      } else setTick((n) => n + 1);
    }, 1000);
    return () => clearInterval(tick);
  }, [rl, autoResume]);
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
  return html`
    <div id="rateLimitCard" role="status">
      <div class="rl-main">
        <b>${PDC.t('gui.rate_limit.title', null, 'Rate limited')}</b>
        <span class="muted">${provider}</span>
        <span class="rl-countdown">${PDC.t('gui.rate_limit.resets_in', null, 'Limits reset in')} ${fmtRemaining(rl.reset_at - Date.now() / 1000)}</span>
      </div>
      <label class="chip composer-toggle" title=${PDC.t('gui.rate_limit.auto_resume_title', null, 'Resume this task automatically when the provider cooldown expires. Off = the task stays paused until you run it again.')}>
        <input type="checkbox" checked=${!!rl.auto_resume} disabled=${busy} onChange=${toggle} />
        <b>${PDC.t('gui.rate_limit.auto_resume', null, 'Auto-continue when limits reset')}</b>
      </label>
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
  useEffect(() => {
    alive.current = true;
    PDC.api('/api/voice/status', undefined, 'GET').then((j) => {
      if (alive.current && j && j.available === true) setSt((x) => ({ ...x, available: true }));
    }).catch(() => {});
    return () => {
      alive.current = false;
      const cap = live.current;
      live.current = null;
      if (cap) {
        clearTimeout(cap.timer);
        try { cap.recorder.stop(); } catch (e) { /* already inactive */ }
        cap.stream.getTracks().forEach((t) => t.stop());
      }
    };
  }, []);

  const finish = async (cap) => {
    cap.stream.getTracks().forEach((t) => t.stop());
    if (!alive.current) return;
    try {
      if (!cap.chunks.length) {
        PDC.toast(PDC.t('gui.voice.no_audio', null, 'No audio was captured.'), true);
        return;
      }
      const blob = new Blob(cap.chunks, { type: cap.recorder.mimeType || 'audio/webm' });
      const audio = await blobToWavBase64(blob);
      const j = await PDC.api('/api/voice/transcribe', {
        audio, sample_rate: DICTATION_RATE, channels: 1 }, 'POST');
      if (!alive.current) return;
      const text = String((j && j.text) || '').trim();
      if (j && j.ok && text) insertDictation(text);
      else if (j && j.ok) PDC.toast(PDC.t('gui.voice.no_speech', null, 'No speech was recognized.'), true);
      else PDC.toast(PDC.t('gui.voice.failed', null, 'Dictation failed.') + ' ' + String((j && j.error) || ''), true);
    } catch (e) {
      if (alive.current) PDC.toast(PDC.t('gui.voice.failed', null, 'Dictation failed.'), true);
    } finally {
      if (alive.current) setSt((x) => ({ ...x, busy: false }));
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
    if (!alive.current) { stream.getTracks().forEach((t) => t.stop()); return; }
    let recorder;
    try {
      recorder = new MediaRecorder(stream);
    } catch (e) {
      stream.getTracks().forEach((t) => t.stop());
      PDC.toast(PDC.t('gui.voice.unsupported', null, 'Microphone capture is not supported in this window.'), true);
      return;
    }
    const cap = { recorder, stream, chunks: [], timer: 0 };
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

function Composer() {
  const s = S.status, j = job(), m = MODES[S.mode] || MODES['auto-route'];
  const taRef = useRef(null);
  const dragDepthRef = useRef(0);
  const histRef = useRef({ index: -1, savedDraft: '' });
  const [menuOpen, setMenuOpen] = useState(false);
  const forceStopReady = useForceStopReady(j);
  useEffect(() => {
    loadSlashCommands(true);
  }, [s.root]);
  useEffect(() => {                       // swap drafts on mode change (the DOM
    histRef.current.index = -1;
    if (taRef.current) {                   // textarea is never re-created, so its
      taRef.current.value = S.drafts[S.mode] || '';
      inputEl = taRef.current;
    }
  }, [S.mode]);
  useEffect(() => {                       // the mode menu: Esc / Tab / outside click close it
    if (!menuOpen) return undefined;
    const items = () => Array.from(document.querySelectorAll('#modeMenu [role="menuitemradio"]'));
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault(); setMenuOpen(false);
        const pill = $('modePill'); if (pill) pill.focus();
      } else if (e.key === 'Tab') setMenuOpen(false);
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
      if (!e.target.closest || !e.target.closest('#modeBar')) setMenuOpen(false);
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
  const steerable = j && j.kind === 'task' && s.allow_steering;
  const hasImageProfile = Object.values(s.calibration || {}).some((c) => c && c.is_image_model);
  const setMode = (k) => {
    // One shared draft across the pill modes: the text in the box follows
    // the user into whichever mode they pick.
    const text = taRef.current ? taRef.current.value : (S.drafts[S.mode] || '');
    S.drafts[S.mode] = text;
    S.drafts[k] = text;
    writeDraft(text);
    S.howDrawer.open = false;              // leaving legacy How closes its drawer
    S.mode = k;
    if (k === 'new' && !opt('new', 'project')) {
      S.opts.new.project = s.suggested_new_project || '';
    }
    S.ui.previousPrompt = null;
    S.ui.modeConfirm = null;               // a mode switch drops the choice
    if (k !== 'auto') S.ui.modeCheck = null;
    else scheduleModeCheck(S.drafts.auto || '');
    try { localStorage.setItem('pedacito_mode', k); } catch (e) {}
    writeDraft(S.drafts[k] || '');
    S.ui.optsOpen = false;
    emit();
  };
  const autoText = (S.drafts.auto || '').trim();
  const nudge = S.mode === 'auto' && !j && S.ui.modeCheck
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
  const optsBox = !S.ui.optsOpen ? null : (() => {
    let style = '';
    const panel = document.getElementById('chatPanel');
    const anchor = document.getElementById('optsBtn') || document.getElementById('composerBtns');
    if (panel && anchor) {
      const pr = panel.getBoundingClientRect();
      const ar = anchor.getBoundingClientRect();
      const pad = 8, gap = 6;
      const maxH = Math.max(80, Math.min(320, ar.top - pr.top - gap - pad));
      const top = Math.max(pr.top + pad, ar.top - gap - maxH);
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
      <${PromptQueueDrawer} />
      ${S.btw.open ? BtwOverlay() : null}
      <div class="composer-resizer"
           title="Drag to resize composer (double-click to toggle expand/compact)"
           onMousedown=${dragComposer} onDblclick=${toggleComposer}></div>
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
      <div id="modeBar">
        <button id="modePill" type="button" class=${'mode-pill' + (menuOpen ? ' open' : '')}
                aria-haspopup="menu" aria-expanded=${menuOpen ? 'true' : 'false'}
                aria-label=${PDC.t('gui.mode.pill_aria', null, 'Chat mode: ' + (S.mode === 'new' ? 'New Project' : (MODES[S.mode] || m).label) + '. Change mode')}
                title=${PDC.t('gui.mode.pill_title', null, 'Choose how your message is handled')}
                onClick=${() => setMenuOpen(!menuOpen)}>
          <span class="mode-pill-glyph" aria-hidden="true">${m.glyph || ''}</span>
          <b>${S.mode === 'new' ? PDC.t('gui.mode.new.label', null, 'New Project') : PDC.t('gui.mode.' + S.mode + '.label', null, m.label)}</b>
          <span aria-hidden="true">\u25BE</span>
        </button>
        ${!menuOpen ? null : (() => {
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
        })()}
      </div>
      <p id="modeHint">
        ${!s.root && (S.mode === 'task' || S.mode === 'auto' || S.mode === 'plan' || S.mode === 'auto-route') ? PDC.t('gui.composer.open_project_first', null, 'Open a project first. ') : null}
        ${!s.root && S.mode === 'explain'
          ? html`${PDC.t('gui.composer.scratchpad_prefix', null, 'Workspace: ')}<b>${PDC.t('gui.composer.scratchpad_name', null, 'Scratchpad (no project open)')}</b> \u2014 ${PDC.t('gui.composer.scratchpad_runs_on', null, 'answers run on ')}<b>${s.model || PDC.t('gui.composer.selected_profile', null, 'the selected profile')}</b>. `
          : null}
        ${!s.root && S.mode === 'new' ? PDC.t('gui.composer.new_becomes_ws', null, 'The new project becomes your workspace when it is created. ') : null}
        ${needIndex
          ? html`${PDC.t('gui.composer.no_index_yet', null, 'No index yet \u2014 build one to start:')}
              <button class="small primary" disabled=${!!j} onClick=${() => buildIndex(false)}>${PDC.t('gui.composer.quick_index', null, 'Quick (no summaries)')}</button>
              <button class="small" disabled=${!!j} onClick=${() => confirmAiSummaries()}>${PDC.t('gui.composer.ai_summaries', null, 'AI summaries\u2026')}</button>`
          : PDC.t('gui.mode.' + S.mode + '.hint', null, m.hint)}
      </p>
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
          <span key=${i} class="attach attach-img">
            <img class="attach-thumb" src=${a.data_url || a.thumb || ''} alt=${a.name || 'image'} />
            <span class="attach-name">${a.name}</span>
            <button title=${PDC.t('gui.attach.remove', null, 'remove')} onClick=${() => { S.attachments.splice(i, 1); emit(); }}>\u2715</button>
          </span>` : html`
          <span key=${i} class="attach">\uD83D\uDCCE ${a.name} \u00B7 ${PDC.fmtInt((a.text || '').length)} chars
            <button title=${PDC.t('gui.attach.remove', null, 'remove')} onClick=${() => { S.attachments.splice(i, 1); emit(); }}>\u2715</button>
          </span>`)}
      </div>
      ${S.pinned.length ? html`
        <div id="pinnedRow" title="Explicit context pinned for this session (also sent as request pins)">
          <span class="pinned-title">\uD83D\uDCCC Pinned</span>
          ${S.pinned.map((p, i) => html`
            <span key=${'p' + i} class=${'pin ' + (p.kind === 'symbol' ? 'symbol' : 'file')}
                  title=${p.detail || p.label}>
              ${p.kind === 'symbol' ? '\u0192' : '\u25A4'} ${p.label}
              <button title="unpin" onClick=${() => removePinned(i)}>\u2715</button>
            </span>`)}
          <button class="pin-clear" title="unpin everything" onClick=${() => { S.pinned = []; emit(); }}>clear</button>
        </div>` : null}
      <textarea id="input" rows="3" spellcheck="true" ref=${taRef}
                placeholder=${j ? (steerable ? PDC.t('gui.composer.steer_ph', null, 'Type a note to steer the model (Enter)\u2026') : PDC.t('gui.composer.queue_ph', null, 'Type a follow-up to queue (Enter)\u2026')) : PDC.t('gui.mode.' + S.mode + '.ph', null, m.ph)}
                disabled=${!!(j && j.cancelled && !forceStopReady)}
                onpaste=${handlePromptPaste}
                oninput=${(e) => {
                  histRef.current.index = -1;
                  S.drafts[S.mode] = e.target.value;
                  writeDraft(e.target.value);       // F5 must not lose it
                  scheduleModeCheck(e.target.value);
                  requestContextSuggest(e.target.value, e.target.selectionStart);
                  requestSlashSuggest(e.target.value, e.target.selectionStart);
                  const rb = $('refineBtn');
                  if (rb) rb.disabled = S.ui.refining || !e.target.value.trim(); }}
                onclick=${(e) => {
                  requestContextSuggest(e.target.value, e.target.selectionStart);
                  requestSlashSuggest(e.target.value, e.target.selectionStart);
                }}
                onblur=${() => setTimeout(() => { if (S.ui.suggest) clearContextSuggest(); if (S.ui.slashSuggest) clearSlashSuggest(); }, 180)}
                onkeydown=${(e) => {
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
                    if (e.key === 'Escape') {
                      e.preventDefault(); clearContextSuggest(); return;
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
                    if (e.key === 'Escape') {
                      e.preventDefault(); clearSlashSuggest(); return;
                    }
                  }
                  if (e.key === 'Escape' && !menuOpen && !S.ui.optsOpen && !document.querySelector('.overlay')) {
                    if (j && (!j.cancelled || forceStopReady)) {
                      e.preventDefault();
                      e.stopPropagation();
                      stop(forceStopReady);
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
                  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
                    e.preventDefault(); clearContextSuggest();
                    histRef.current.index = -1;
                    if (j && !steerable) queuePrompt();
                    else send();
                  }
                }} />
      <div id="composerBtns">
        <button id="btwBtn" class="small btw-btn" aria-expanded=${S.btw.open ? 'true' : 'false'}
                title="Ask a side question that never touches this chat (/btw QUESTION)"
                onClick=${btwToggle}>/btw${S.btw.unread ? html`<span class="btw-dot" role="img" aria-label="new /btw answer"></span>` : null}</button>
        <button id="helpBtn" class="small help-btn" aria-haspopup="dialog" aria-expanded=${S.howDrawer.open ? 'true' : 'false'}
                title=${PDC.t('gui.help.button_title', null, 'Ask how to use pedacito (/how QUESTION). Answers stay out of this chat thread.')}
                onClick=${helpToggle}>? ${PDC.t('gui.help.button', null, 'Help')}</button>
        <${VoiceMic} />
        <button id="attachBtn" title=${PDC.t('gui.composer.attach_title', null, 'Attach text files or images (or drag/paste here)')}
                disabled=${!!j} onClick=${() => $('filePick').click()}>\uD83D\uDCCE ${PDC.t('gui.composer.attach', null, 'Attach')}</button>
        ${hasImageProfile ? html`
          <button id="imageGenBtn" class="ghost"
                  title=${PDC.t('gui.composer.image_title', null, 'Generate an image')}
                  onClick=${imageGenDialog}>\uD83C\uDFA8</button>` : null}
        <button id="optsBtn" class="ghost" hidden=${!OPTS[S.mode].length}
                onClick=${() => { S.ui.optsOpen = !S.ui.optsOpen; emit(); }}>${PDC.t('gui.composer.options', null, 'Options')} \u25BE</button>
        <button id="refineBtn" class="ghost${S.ui.refining ? ' busy' : ''}"
                title=${PDC.t('gui.composer.refine_title', null, 'expand this brief into a full spec with interface contracts (one architect call)')}
                disabled=${!!j || S.ui.refining || !(S.drafts[S.mode] || '').trim()}
                onClick=${refinePrompt}>${S.ui.refining ? '\u2726 ' + PDC.t('gui.composer.refining', null, 'Refining\u2026') : '\u2726 ' + PDC.t('gui.composer.refine', null, 'Refine Prompt')}</button>
        <button id="undoRefineBtn" class="ghost" hidden=${S.ui.previousPrompt == null}
                title=${PDC.t('gui.composer.undo_refine_title', null, 'restore the prompt as it was before refining')}
                onClick=${undoRefine}>\u21B6 ${PDC.t('gui.composer.undo_refine', null, 'Undo Refine')}</button>
        <button id="creativeBtn" class=${'ghost' + (S.creative ? ' on' : '')}
                hidden=${S.mode === 'explain'}
                aria-pressed=${S.creative ? 'true' : 'false'}
                title=${PDC.t('gui.composer.creative_title', null, 'Creative / UI-polish mode: warmer sampling, a designer persona and full-page rewrites for UI work. Off = design tasks are still auto-detected.')}
                onClick=${toggleCreative}>${S.creative ? '\u2728 ' + PDC.t('gui.composer.creative_on', null, 'Creative: on') : '\u2728 ' + PDC.t('gui.composer.creative', null, 'Creative')}</button>
        <label class="chip composer-toggle" id="autoRouteChip"
              title=${PDC.t('gui.auto_route_title', null, 'Specialist model delegation (auto_route_specialties): each task is sent to the model profile whose specialties fit it best (model-card tags, or explicit specialties in Settings \u2192 Profiles). Separate from chat-mode routing (Ask/Task/Auto/Plan). Switches happen at task boundaries only, with a clean VRAM handoff when the profiles share one local server.')}>
          <input type="checkbox" checked=${!!s.auto_route_specialties}
                 onChange=${(e) => setAutoRoute(e.target.checked)} />
          <b>\u2726 ${PDC.t('gui.auto_route', null, 'Auto-delegate')}</b>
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
        <span class="grow muted small-text" id="sendHint">${steerable ? PDC.t('gui.composer.steer_hint', null, 'delivered at the next lookup step') : ''}</span>
        ${j ? html`<button id="queueBtn" class="ghost"
              title=${PDC.t('gui.queue.queue_title', null, 'queue this follow-up prompt to run after the current job finishes')}
              disabled=${!!(j && j.cancelled && !forceStopReady)}
              onClick=${queuePrompt}>${PDC.t('gui.queue.queue', null, 'Queue')}</button>` : null}
        ${(() => {
          const sendSem = j ? stopButtonLabel(j, forceStopReady)
            : (S.mode === 'auto' ? (opt('auto', 'plan_only') ? PDC.t('gui.composer.plan_only', null, 'Plan only') : PDC.t('gui.mode.auto.send', null, 'Apply & run')) : PDC.t('gui.mode.' + S.mode + '.send', null, m.send));
          const usePicard = !j;
          const sendLabel = usePicard ? PDC.picardText(sendSem) : sendSem;
          const sendTitle = usePicard ? PDC.picardTitle(sendSem) : '';
          return html`<button id="sendBtn" class=${j ? 'danger' : 'primary'}
                  title=${sendTitle || null}
                  disabled=${!!(j && j.cancelled && !forceStopReady)}
                  onClick=${() => { if (j) stop(forceStopReady); else send(); }}>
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
  ];
}


function OptField(props) {
  const o = props.o, mode = S.mode;
  const val = opt(mode, o.k);
  const set = useCallback((v) => { S.opts[mode][o.k] = v; saveOpts(); emit(); }, [o.k, mode]);
  let el;
  if (o.k === 'architect_provider') {
    // Hybrid Stage-1 planner: the choices are the live profile list (the
    // static OPTS table cannot know them), each labeled with its model.
    const s = S.status || {};
    const names = s.profiles || [];
    const models = s.profile_models || {};
    const cur = val || s.architect_provider || '';
    el = html`<select value=${cur} onchange=${(e) => set(e.target.value)}>
      <option value="">None (single-model runs)</option>
      ${names.map((n) => html`<option key=${n} value=${n}>${n + (models[n] ? ' \u00b7 ' + models[n] : '')}</option>`)}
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


export { inputEl, stick, MAX_IMAGE_ATTACH_BYTES, MAX_IMAGE_ATTACHMENTS, ALLOWED_IMAGE_MIMES, inferImageMime, makeImageThumb, attachFiles, handlePromptPaste, MessageList, Hello, MessageView, UserMsg, AssistantMsg, FoldMsg, SystemMsg, confirmAiSummaries, QuestionCard, ReviewCard, HandoffButtons, sessionsTree, sessionsHandoff, refinePrompt, undoRefine, toggleCreative, ctxSuggestTimer, contextMention, clearContextSuggest, requestContextSuggest, insertPinned, removePinned, openRulesDialog, Composer, OptField };
