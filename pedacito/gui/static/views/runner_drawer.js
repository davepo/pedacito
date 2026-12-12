// pedacito gui view -- Interactive Streaming Command Runner / Terminal Drawer (F-05).
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, render, useEffect, useRef, useState } from '../vendor.js';
import { PDC, S, copyText, emit, h, setPromptDraft } from '../app.js';

const HISTORY_KEY = 'pedacito_runner_history';
const MAX_HISTORY = 50;
const MAX_OUT_CHARS = 200000;

const SENSITIVE_CMD_RE = /(?:--(?:access-?token|refresh-?token|client-?secret|api-?key|token|password|passwd|secret|auth|bearer)(?:=|\s|$)|(?:^|\s)(?:-u(?:\s*|=\s*)|--user(?:=|\s+))["']?[^:\s"']+:[^"'\s]+["']?|\b[A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL)[A-Z0-9_]*=\S+|Authorization:\s*(?:Bearer|Basic|Token)\s+[^\s"']+|\bBearer\s+[A-Za-z0-9._~+/=-]{6,}|[a-z][a-z0-9+.-]*:\/\/[^:\s/@]*:[^@\s]+@)/i;
const SENSITIVE_TOKEN_RE = /\b(?:sk-(?:proj-|ant-|live-|or-v1-|svcacct-)?[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}|AIza[0-9A-Za-z_-]{6,}|xox[baprs]-[A-Za-z0-9-]{6,}|AKIA[0-9A-Z]{8,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{4,})?)\b/;

function isSensitiveCommand(cmd) {
  const s = String(cmd || '');
  return SENSITIVE_CMD_RE.test(s) || SENSITIVE_TOKEN_RE.test(s);
}

function redactCommandForHandoff(cmd) {
  let s = String(cmd || '');
  if (!s) return '';
  s = s.replace(/([a-z][a-z0-9+.-]*:\/\/)([^:\s/@]*):([^@\s]+)@/gi, '$1[REDACTED]:[REDACTED]@');
  s = s.replace(/((?:^|\s)(?:-u\s*|--user(?:=|\s+)))(["'])[^:\s"']*:[^"']+\2/gi, '$1$2[REDACTED]$2');
  s = s.replace(/((?:^|\s)(?:-u\s*|--user(?:=|\s+)))[^:\s"']+:[^\s"']+/gi, '$1[REDACTED]');
  s = s.replace(/(--(?:access-?token|refresh-?token|client-?secret|api-?key|token|password|passwd|secret|auth|bearer)=)(?:"[^"]*"|'[^']*'|\S+)/gi, '$1[REDACTED]');
  s = s.replace(/(--(?:access-?token|refresh-?token|client-?secret|api-?key|token|password|passwd|secret|auth|bearer)\s+)(?:"[^"]*"|'[^']*'|\S+)/gi, '$1[REDACTED]');
  s = s.replace(/\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL)[A-Z0-9_]*=)(?:"[^"]*"|'[^']*'|\S+)/gi, '$1[REDACTED]');
  s = s.replace(/\b(Authorization:\s*(?:Bearer|Basic|Token)\s+)[^\s"']+/gi, '$1[REDACTED]');
  s = s.replace(/\b(Bearer\s+)(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{6,}/gi, '$1[REDACTED]');
  s = s.replace(/\b(?:sk-(?:proj-|ant-|live-|or-v1-|svcacct-)?[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}|AIza[0-9A-Za-z_-]{6,}|xox[baprs]-[A-Za-z0-9-]{6,}|AKIA[0-9A-Z]{8,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{4,})?)\b/g, '[REDACTED]');
  return s;
}

function historyStorageKey() {
  const root = (S && S.status && S.status.root) ? String(S.status.root) : '';
  return root ? HISTORY_KEY + ':' + root : HISTORY_KEY;
}

function scrubHistoryKey(key) {
  try {
    const raw = localStorage.getItem(key);
    if (raw == null) return [];
    const arr = JSON.parse(raw || '[]');
    if (!Array.isArray(arr)) {
      try { localStorage.setItem(key, '[]'); } catch (e) {}
      return [];
    }
    const safe = arr.filter((x) => typeof x === 'string' && !isSensitiveCommand(x));
    if (safe.length !== arr.length) {
      try { localStorage.setItem(key, JSON.stringify(safe)); } catch (e) {}
    }
    return safe;
  } catch (e) { return []; }
}

function scrubLegacyHistory() {
  return scrubHistoryKey(HISTORY_KEY);
}

function readHistory() {
  const key = historyStorageKey();
  if (key !== HISTORY_KEY) scrubLegacyHistory();
  return scrubHistoryKey(key);
}

scrubLegacyHistory();

function pushHistory(cmd) {
  const c = String(cmd || '').trim();
  if (!c || isSensitiveCommand(c)) return readHistory();
  const list = readHistory().filter((x) => x !== c);
  list.push(c);
  if (list.length > MAX_HISTORY) list.splice(0, list.length - MAX_HISTORY);
  try { localStorage.setItem(historyStorageKey(), JSON.stringify(list)); } catch (e) {}
  return list;
}

const RUNNER = {
  id: '',
  root: '',
  running: false,
  command: '',
  timeout: 60,
  output: '',
  truncatedChars: 0,
  offset: 0,
  exitCode: null,
  timedOut: false,
  cancelled: false,
  durationMs: 0,
  error: '',
  procs: [],
  timer: 0,
  subs: new Set(),
};

function notifyRunner() {
  RUNNER.subs.forEach((fn) => fn());
}

function stopPolling() {
  if (RUNNER.timer) {
    clearTimeout(RUNNER.timer);
    RUNNER.timer = 0;
  }
}

function pollStream() {
  if (!RUNNER.id) return;
  const runId = RUNNER.id;
  const runRoot = RUNNER.root;
  PDC.api('/api/runner/stream?id=' + encodeURIComponent(runId) + '&offset=' + RUNNER.offset).then((j) => {
    if (RUNNER.id !== runId || RUNNER.root !== runRoot || (S.status.root && S.status.root !== runRoot)) return;
    if (!j || j._status === 404) {
      RUNNER.running = false;
      stopPolling();
      notifyRunner();
      return;
    }
    if (j.chunk) {
      const combined = RUNNER.output + j.chunk;
      if (combined.length > MAX_OUT_CHARS) {
        RUNNER.truncatedChars += combined.length - MAX_OUT_CHARS;
        RUNNER.output = combined.slice(-MAX_OUT_CHARS);
      } else {
        RUNNER.output = combined;
      }
    }
    if (typeof j.next_offset === 'number') RUNNER.offset = j.next_offset;
    RUNNER.running = !!j.running;
    RUNNER.exitCode = j.exit_code;
    RUNNER.timedOut = !!j.timed_out;
    RUNNER.cancelled = !!j.cancelled;
    RUNNER.durationMs = Number(j.duration_ms || 0);
    if (Array.isArray(j.processes)) RUNNER.procs = j.processes;
    notifyRunner();
    if (RUNNER.running) {
      RUNNER.timer = setTimeout(pollStream, 180);
    } else {
      stopPolling();
    }
  }, () => {
    if (RUNNER.running) RUNNER.timer = setTimeout(pollStream, 500);
  });
}

function refreshProcs() {
  if (!S.status.root) return Promise.resolve();
  return PDC.api('/api/procs').then((j) => {
    if (j && j.ok && Array.isArray(j.processes)) {
      RUNNER.procs = j.processes;
      notifyRunner();
    }
  }, () => {});
}

function startRunnerCommand(cmd, timeoutSec) {
  if (!S.status.root) {
    PDC.toast(PDC.t('gui.runner.no_project', null, 'Open a project first.'), true);
    return;
  }
  const text = String(cmd || '').trim();
  const target = selectedRunnerCommand();
  const effective = text || (target && target.command) || '';
  if (!effective) {
    PDC.toast(PDC.t('gui.runner.need_cmd', null, 'Type a command or pick a target first.'), true);
    return;
  }
  const startRoot = S.status.root || '';
  const timeout = Math.max(1, Math.min(600, Number(timeoutSec || 60) || 60));
  stopPolling();
  RUNNER.id = '';
  RUNNER.root = startRoot;
  RUNNER.running = true;
  RUNNER.command = effective;
  RUNNER.timeout = timeout;
  RUNNER.output = '';
  RUNNER.truncatedChars = 0;
  RUNNER.offset = 0;
  RUNNER.exitCode = null;
  RUNNER.timedOut = false;
  RUNNER.cancelled = false;
  RUNNER.durationMs = 0;
  RUNNER.error = '';
  notifyRunner();

  PDC.api('/api/runner/start', { command: effective, timeout: timeout }).then((j) => {
    if (S.status.root !== startRoot || RUNNER.root !== startRoot) return;
    if (!j || !j.ok) {
      RUNNER.running = false;
      RUNNER.error = (j && j.detail) || PDC.t('gui.runner.start_failed', null, 'Could not start command.');
      PDC.toast(RUNNER.error, true);
      notifyRunner();
      return;
    }
    pushHistory(effective);
    RUNNER.id = j.id;
    RUNNER.command = j.command || effective;
    notifyRunner();
    pollStream();
  }, () => {
    RUNNER.running = false;
    RUNNER.error = PDC.t('gui.runner.start_failed', null, 'Could not start command.');
    notifyRunner();
  });
}

function stopRunnerCommand() {
  if (!RUNNER.id && !RUNNER.running) return;
  const runId = RUNNER.id;
  const runRoot = RUNNER.root;
  if (runRoot && S.status.root && runRoot !== S.status.root) return;
  PDC.api('/api/runner/stop', { id: runId }).then((j) => {
    if (RUNNER.id !== runId || RUNNER.root !== runRoot) return;
    RUNNER.running = false;
    RUNNER.cancelled = true;
    if (j && Array.isArray(j.processes)) RUNNER.procs = j.processes;
    stopPolling();
    pollStream();
    notifyRunner();
  }, () => {});
}

function killBgProc(name) {
  PDC.api('/api/procs', { action: 'stop', name: name }).then((j) => {
    if (j && Array.isArray(j.processes)) RUNNER.procs = j.processes;
    PDC.toast((j && j.detail) || ('Stopped ' + name), !(j && j.ok));
    notifyRunner();
  }, () => {});
}

function runnerSrc(page, rev) {
  return '/api/runner/preview/' + String(page).split('/').map(encodeURIComponent).join('/') + '?v=' + rev;
}

function loadRunnerTargets(force) {
  if (!S.status.root) {
    S.ws.targets = null;
    S.ws.runOut = null;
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

function selectedRunnerCommand() {
  const t = S.ws.targets || {};
  return (t.commands || []).find((c) => c.id === S.ws.runCmd) || null;
}

function fixRunnerCrash() {
  if (!RUNNER.command) return;
  if (RUNNER.root && S.status.root && RUNNER.root !== S.status.root) return;
  const safeCommand = redactCommandForHandoff(RUNNER.command);
  const parts = [
    'Fix this crash.', '',
    'Command: ' + safeCommand,
    'Exit code: ' + (RUNNER.exitCode == null ? '?' : RUNNER.exitCode),
  ];
  if (RUNNER.timedOut) parts.push('The command timed out.');
  if (RUNNER.truncatedChars > 0) {
    parts.push('Note: Output was truncated (' + RUNNER.truncatedChars + ' earlier characters discarded; showing tail).');
  }
  if (RUNNER.output) parts.push('', 'Output:', RUNNER.output.slice(-6000));
  parts.push('', 'Reproduce the failing command, find the cause, and fix it. Re-run the command afterwards and report the result.');
  setPromptDraft(parts.join('\n'), 'task');
  PDC.toast('Crash context put in the Task composer.');
}

function RunnerConsole({ compact }) {
  const [, force] = useState(0);
  const [cmdInput, setCmdInput] = useState(() => S.ws.runCustom || '');
  const [timeoutInput, setTimeoutInput] = useState(() => String(RUNNER.timeout || 60));
  const [copied, setCopied] = useState(false);
  const histRef = useRef({ index: -1, saved: '' });
  const preRef = useRef(null);
  const stickRef = useRef(true);

  if (RUNNER.root && S.status.root && RUNNER.root !== S.status.root) {
    stopPolling();
    RUNNER.id = '';
    RUNNER.root = S.status.root;
    RUNNER.running = false;
    RUNNER.command = '';
    RUNNER.output = '';
    RUNNER.truncatedChars = 0;
    RUNNER.offset = 0;
    RUNNER.exitCode = null;
    RUNNER.timedOut = false;
    RUNNER.cancelled = false;
    RUNNER.durationMs = 0;
    RUNNER.error = '';
  }

  useEffect(() => {
    scrubLegacyHistory();
    const fn = () => force((x) => x + 1);
    RUNNER.subs.add(fn);
    refreshProcs();
    return () => { RUNNER.subs.delete(fn); };
  }, []);

  useEffect(() => {
    const el = preRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [RUNNER.output, RUNNER.running]);

  const targets = S.ws.targets || { web: [], commands: [] };
  const cmds = targets.commands || [];

  const onInputKey = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      histRef.current.index = -1;
      startRunnerCommand(cmdInput, timeoutInput);
      return;
    }
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      const list = readHistory();
      if (!list.length) return;
      e.preventDefault();
      const hs = histRef.current;
      if (e.key === 'ArrowUp') {
        if (hs.index < 0) { hs.saved = cmdInput; hs.index = list.length - 1; }
        else if (hs.index > 0) hs.index -= 1;
        setCmdInput(list[hs.index]);
        S.ws.runCustom = list[hs.index];
      } else if (hs.index >= 0) {
        if (hs.index < list.length - 1) { hs.index += 1; setCmdInput(list[hs.index]); }
        else { hs.index = -1; setCmdInput(hs.saved); }
        S.ws.runCustom = cmdInput;
      }
    }
  };

  const hasResult = !!(RUNNER.command || RUNNER.output || RUNNER.error);
  const statusOk = !RUNNER.running && RUNNER.exitCode === 0 && !RUNNER.timedOut && !RUNNER.cancelled && !RUNNER.error;
  const activeProcs = (RUNNER.procs || []).filter((p) => p.status === 'running' || !compact);

  return html`
    <div class="runner-drawer-body">
      <div class="runner-cmd">
        <select title="detected runnable target" value=${S.ws.runCmd}
                onchange=${(e) => {
                  S.ws.runCmd = e.target.value;
                  const t = cmds.find((c) => c.id === e.target.value);
                  if (t) { setCmdInput(t.command); S.ws.runCustom = t.command; }
                  emit();
                }}>
          ${cmds.length ? cmds.map((c) => html`<option key=${c.id} value=${c.id}>${c.label}</option>`)
            : html`<option value="">no entrypoint detected</option>`}
        </select>
        <input type="text" class="grow" id="runnerCmdInput" spellcheck="false"
               value=${cmdInput}
               placeholder=${PDC.t('gui.runner.cmd_ph', null, 'Type command (argv, no shell; Up/Down history)\u2026')}
               oninput=${(e) => { setCmdInput(e.target.value); S.ws.runCustom = e.target.value; }}
               onkeydown=${onInputKey} />
        <label class="runner-timeout" title=${PDC.t('gui.runner.timeout_title', null, 'Timeout in seconds (1-600)')}>
          <span class="muted small-text">s</span>
          <input type="number" min="1" max="600" value=${timeoutInput}
                 oninput=${(e) => setTimeoutInput(e.target.value)} />
        </label>
        ${RUNNER.running
          ? html`<button type="button" class="small danger" id="runnerStopBtn" onClick=${stopRunnerCommand}>\u25A0 ${PDC.t('gui.stop', null, 'Stop')}</button>`
          : html`<button type="button" class="small primary" id="runnerRunBtn" onClick=${() => startRunnerCommand(cmdInput, timeoutInput)}>\u25B6 ${PDC.t('gui.run', null, 'Run')}</button>`}
        ${compact ? html`<button type="button" class="small" title=${PDC.t('gui.runner.open_drawer', null, 'Open full terminal drawer')}
                onClick=${openRunnerDrawer}>\u2922</button>` : null}
      </div>
      ${hasResult ? html`
        <div class=${'runner-out' + (RUNNER.running ? ' running' : (statusOk ? '' : ' failed'))}>
          <div class="runner-out-head">
            <b class=${RUNNER.running ? '' : (statusOk ? 'ok' : 'bad')}>
              ${RUNNER.running ? PDC.t('gui.runner.running', null, 'RUNNING')
                : RUNNER.cancelled ? PDC.t('gui.runner.stopped', null, 'STOPPED')
                : RUNNER.timedOut ? PDC.t('gui.runner.timed_out', null, 'TIMED OUT')
                : statusOk ? 'OK \u00B7 exit 0'
                : ('FAILED' + (RUNNER.exitCode != null ? ' \u00B7 exit ' + RUNNER.exitCode : ''))}
            </b>
            <span class="muted small-text ellip">${RUNNER.command}${RUNNER.durationMs ? ' \u00B7 ' + PDC.fmtInt(RUNNER.durationMs) + ' ms' : ''}</span>
            <span class="grow"></span>
            ${RUNNER.output ? html`
              <button type="button" class="ghost small" onClick=${() => {
                const prefix = RUNNER.truncatedChars > 0
                  ? '[Output truncated: ' + RUNNER.truncatedChars + ' earlier characters discarded]\n'
                  : '';
                copyText(prefix + RUNNER.output);
                setCopied(true);
                setTimeout(() => setCopied(false), 1400);
              }}>${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}</button>
              <button type="button" class="ghost small" onClick=${() => {
                RUNNER.output = ''; RUNNER.truncatedChars = 0; RUNNER.error = ''; notifyRunner();
              }}>${PDC.t('gui.clear', null, 'Clear')}</button>` : null}
            ${!RUNNER.running && !statusOk && RUNNER.exitCode !== null ? html`
              <button type="button" class="small danger" onClick=${fixRunnerCrash}>\u2691 ${PDC.t('gui.runner.fix', null, 'Fix This Crash')}</button>` : null}
          </div>
          ${RUNNER.truncatedChars > 0 ? html`
            <div class="note-box warn runner-trunc-banner" style="margin:6px">
              ${PDC.t('gui.runner.truncated', { chars: PDC.fmtInt(RUNNER.truncatedChars) },
                'Output truncated: ' + PDC.fmtInt(RUNNER.truncatedChars) + ' earlier characters discarded (showing last ' + PDC.fmtInt(MAX_OUT_CHARS) + ').')}
            </div>` : null}
          ${RUNNER.error ? html`<div class="note-box err" style="margin:6px">${RUNNER.error}</div>` : null}
          <pre class="runner-pre" ref=${preRef} onScroll=${() => {
            const el = preRef.current;
            if (el) stickRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
          }}>${RUNNER.output || (RUNNER.running ? PDC.t('gui.runner.waiting', null, 'Waiting for output\u2026') : '')}</pre>
        </div>` : null}
      ${activeProcs.length ? html`
        <div class="runner-procs">
          <div class="runner-procs-head">
            <b>${PDC.t('gui.runner.bg_procs', null, 'Active Background Processes')}</b>
            <span class="muted small-text grow">(${activeProcs.length})</span>
            <button type="button" class="ghost small" onClick=${refreshProcs}>\u27F3</button>
          </div>
          <div class="runner-procs-table">
            ${activeProcs.slice(0, 12).map((p) => html`
              <div key=${p.name} class="runner-proc-row">
                <span class=${'tag' + (p.status === 'running' ? ' act' : '')}>${p.status}</span>
                <b class="mono small-text">${p.name}</b>
                <span class="muted small-text">pid ${p.pid || 0}</span>
                <span class="mono small-text ellip grow">${p.command || ''}</span>
                ${p.url ? html`<span class="tag">${p.url}</span>` : null}
                ${p.status === 'running' ? html`
                  <button type="button" class="small danger" onClick=${() => killBgProc(p.name)}>
                    ${PDC.t('gui.runner.kill', null, 'Kill')}
                  </button>` : null}
              </div>`)}
          </div>
        </div>` : null}
    </div>`;
}

function openRunnerPreview() {
  if (S.ws.runPage) window.open(runnerSrc(S.ws.runPage, S.ws.runRev), '_blank', 'noopener,noreferrer');
}

function RunnerTabView() {
  const s = S.status;
  if (!s.root) return html`<div class="tip">Open a project to preview and run it.</div>`;
  const t = S.ws.targets || { web: [], commands: [] };
  const web = t.web || [];
  return [
    html`
      <div key="preview" class="runner-preview">
        <div class="ws-tools">
          <select class="grow" title="static page to preview" value=${S.ws.runPage}
                  disabled=${!web.length}
                  onchange=${(e) => { S.ws.runPage = e.target.value; S.ws.runRev++; emit(); }}>
            ${web.length ? web.map((p) => html`<option key=${p.path} value=${p.path}>${p.path}</option>`)
              : html`<option value="">no HTML entrypoint</option>`}
          </select>
          <button type="button" class="small" disabled=${!S.ws.runPage}
                  title="reload the live preview" onClick=${() => { S.ws.runRev++; emit(); }}>\u27F3 Reload Preview</button>
          <button type="button" class="small" disabled=${!S.ws.runPage}
                  title="open this page in a browser tab"
                  onClick=${openRunnerPreview}>\u2197 New tab</button>
        </div>
        ${S.ws.runPage
          ? html`<iframe class="runner-frame" sandbox="allow-scripts"
                         title=${'Live app preview of ' + S.ws.runPage}
                         src=${runnerSrc(S.ws.runPage, S.ws.runRev)}></iframe>`
          : html`<div class="tip">No <code>index.html</code>, <code>public/index.html</code> or <code>dist/index.html</code> yet \u2014 create one and it appears here live.</div>`}
      </div>`,
    html`<${RunnerConsole} key="console" compact=${true} />`,
  ];
}

function openRunnerDrawer() {
  if (!S.status.root) {
    PDC.toast(PDC.t('gui.runner.no_project', null, 'Open a project first.'), true);
    return;
  }
  scrubLegacyHistory();
  loadRunnerTargets(true);
  const mount = h('div', { class: 'runner-modal-wrap' });
  PDC.modal(
    PDC.t('gui.runner.drawer_title', null, 'Command Runner & Background Processes'),
    mount,
    [{ label: PDC.t('common.close', null, 'Close') }],
    {
      wide: true,
      onClose: () => { render(null, mount); },
    }
  );
  render(html`<${RunnerConsole} compact=${false} />`, mount);
  setTimeout(() => {
    const inp = mount.querySelector('#runnerCmdInput');
    if (inp) inp.focus();
  }, 30);
}

export { RunnerTabView, openRunnerDrawer, loadRunnerTargets, runnerSrc, fixRunnerCrash, isSensitiveCommand, redactCommandForHandoff };
