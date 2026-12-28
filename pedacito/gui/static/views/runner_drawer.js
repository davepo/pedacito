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

function historyStorageKey(rootArg) {
  const root = rootArg !== undefined
    ? String(rootArg || '')
    : ((S && S.status && S.status.root) ? String(S.status.root) : '');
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

function readHistory(rootArg) {
  const key = historyStorageKey(rootArg);
  if (key !== HISTORY_KEY) scrubLegacyHistory();
  return scrubHistoryKey(key);
}

scrubLegacyHistory();

function pushHistory(cmd, rootArg) {
  const c = String(cmd || '').trim();
  if (!c || isSensitiveCommand(c)) return readHistory(rootArg);
  const list = readHistory(rootArg).filter((x) => x !== c);
  list.push(c);
  if (list.length > MAX_HISTORY) list.splice(0, list.length - MAX_HISTORY);
  try { localStorage.setItem(historyStorageKey(rootArg), JSON.stringify(list)); } catch (e) {}
  return list;
}

const RUNNERS = new Map(); // workspace root -> { activeId, pending, runs, subs, procs }

const EMPTY_RUN = {
  id: '', root: '', running: false, command: '', timeout: 60, output: '',
  truncatedChars: 0, offset: 0, exitCode: null, timedOut: false,
  cancelled: false, durationMs: 0, error: '', procs: [],
  // WP-9906 5s async backgrounding (Slice 8A): defensively surfaced fields.
  // backgrounded flags an auto-promoted managed background task; jobId is its
  // job/task handle; jobStatus mirrors the backend task status; thresholdMs
  // is the auto-promotion threshold the server applied.
  backgrounded: false, jobId: '', jobStatus: '', thresholdMs: 0,
};

function workspaceState(rootArg) {
  const root = String(rootArg || '');
  let ws = RUNNERS.get(root);
  if (!ws) {
    ws = {
      root: root,
      activeId: '',
      pending: null,
      runs: new Map(),
      subs: new Set(),
      procs: [],
    };
    RUNNERS.set(root, ws);
  }
  return ws;
}

function activeRun(rootArg) {
  const root = String(rootArg || '');
  const ws = workspaceState(root);
  if (ws.pending) return ws.pending;
  if (ws.activeId && ws.runs.has(ws.activeId)) return ws.runs.get(ws.activeId);
  return null;
}

function runById(runId, rootArg) {
  const id = String(runId || '');
  if (!id) return null;
  if (rootArg !== undefined && rootArg !== null) {
    return workspaceState(rootArg).runs.get(id) || null;
  }
  for (const ws of RUNNERS.values()) {
    if (ws.runs.has(id)) return ws.runs.get(id);
  }
  return null;
}

function notifyWorkspace(rootArg) {
  const ws = RUNNERS.get(String(rootArg || ''));
  if (ws) ws.subs.forEach((fn) => fn());
}

function stopPolling(run) {
  if (run && run.timer) {
    clearTimeout(run.timer);
    run.timer = 0;
  }
}

// WP-9906 5s async: live tail for an auto-backgrounded job. Polls the
// backend job snapshot endpoint (`/api/runner/job` -> {backgrounded,
// job_id, command, status, pid, exit_code, log_tail, started_at}) and
// renders the log tail as the live output until the job stops running.
function pollJobTail(run) {
  if (!run || !run.jobId) return;
  stopPolling(run);
  const jobId = run.jobId;
  if (!run.id) run.id = jobId;
  const ws = workspaceState(run.root);
  ws.runs.set(run.id, run);
  const owns = () => ws.runs.get(run.id) === run && run.jobId === jobId;
  PDC.api('/api/runner/job?id=' + encodeURIComponent(jobId) + '&tail=400').then((j) => {
    if (!owns()) return;
    if (!j || j._status === 404) {
      run.running = false;
      run.jobStatus = run.jobStatus || 'unknown';
      stopPolling(run);
      notifyWorkspace(run.root);
      return;
    }
    const tail = typeof j.log_tail === 'string' ? j.log_tail : '';
    if (tail) {
      run.output = tail.length > MAX_OUT_CHARS
        ? (run.truncatedChars += tail.length - MAX_OUT_CHARS, tail.slice(-MAX_OUT_CHARS))
        : tail;
    }
    run.command = run.command || j.command || '';
    run.jobStatus = String(j.status || run.jobStatus || '');
    const stillRunning = run.jobStatus === 'running' && j.backgrounded !== false;
    run.running = stillRunning;
    run.backgrounded = j.backgrounded !== false;
    if (j.started_at > 0) {
      run.durationMs = Math.max(0, Math.round((Date.now() / 1000 - j.started_at) * 1000));
    }
    if (!stillRunning) run.exitCode = (j.exit_code == null ? run.exitCode : j.exit_code);
    notifyWorkspace(run.root);
    if (stillRunning) {
      run.timer = setTimeout(() => pollJobTail(run), 250);
    } else {
      stopPolling(run);
    }
  }, () => {
    if (owns() && run.running) {
      run.timer = setTimeout(() => pollJobTail(run), 500);
    }
  });
}

function pollStream(run) {  if (!run || !run.id) return;
  stopPolling(run);
  const runId = run.id;
  const ws = workspaceState(run.root);
  const owns = () => ws.runs.get(runId) === run;
  PDC.api('/api/runner/stream?id=' + encodeURIComponent(runId) + '&offset=' + run.offset).then((j) => {
    if (run.id !== runId || !owns()) return;
    if (!j || j._status === 404) {
      stopPolling(run);
      if (run.backgrounded && run.jobId) {
        // The foreground stream record is gone but the job itself keeps
        // running: switch to job-snapshot live-tail polling.
        pollJobTail(run);
        return;
      }
      run.running = false;
      notifyWorkspace(run.root);
      return;
    }
    if (!run.command && j.command) run.command = j.command;
    if (j.chunk) {
      const combined = run.output + j.chunk;
      if (combined.length > MAX_OUT_CHARS) {
        run.truncatedChars += combined.length - MAX_OUT_CHARS;
        run.output = combined.slice(-MAX_OUT_CHARS);
      } else {
        run.output = combined;
      }
    }
    if (typeof j.next_offset === 'number') run.offset = j.next_offset;
    run.running = !!j.running;
    run.exitCode = j.exit_code;
    run.timedOut = !!j.timed_out;
    run.cancelled = !!j.cancelled;
    run.durationMs = Number(j.duration_ms || 0);
    // WP-9906 5s async: defensively consume the auto-backgrounding fields
    // Slice 8A may expose on /api/runner/stream. Accepted spellings:
    //   backgrounded / auto_backgrounded (bool), async_job {job_id|id,
    //   backgrounded, status}, job_id / task_id (string), status / state,
    //   background_threshold_ms / threshold_ms.
    // When the backend streams a replacement `tail` snapshot instead of an
    // incremental `chunk` (typical for a backgrounded task), the snapshot
    // replaces the shown output so the live tail keeps one source of truth.
    const bgJob = (j.async_job && typeof j.async_job === 'object')
      ? j.async_job : null;
    run.backgrounded = !!(j.backgrounded || j.auto_backgrounded
      || j.job_id || j.task_id
      || (bgJob && (bgJob.backgrounded || bgJob.job_id || bgJob.id)));
    run.jobId = String(j.job_id || j.task_id
      || (bgJob && (bgJob.job_id || bgJob.id)) || run.jobId || '');
    run.jobStatus = String(j.status || j.state
      || (bgJob && bgJob.status) || run.jobStatus || '');
    run.thresholdMs = Number(j.background_threshold_ms || j.threshold_ms
      || (bgJob && bgJob.threshold_ms) || run.thresholdMs || 0);
    if (!j.chunk && typeof j.tail === 'string' && j.tail) {
      run.output = j.tail;
      if (run.output.length > MAX_OUT_CHARS) {
        run.truncatedChars += run.output.length - MAX_OUT_CHARS;
        run.output = run.output.slice(-MAX_OUT_CHARS);
      }
    }
    if (Array.isArray(j.processes)) {
      run.procs = j.processes;
      ws.procs = j.processes;
    }
    notifyWorkspace(run.root);
    if ((run.running || run.backgrounded) && run.id === runId) {
      // A backgrounded task keeps its live tail streaming even when the
      // backend no longer reports it as the blocking foreground stream.
      run.timer = setTimeout(() => pollStream(run), 180);
    } else {
      stopPolling(run);
    }
  }, () => {
    if (run.id === runId && owns() && run.running) {
      run.timer = setTimeout(() => pollStream(run), 500);
    }
  });
}

function refreshProcs(rootArg) {
  const root = rootArg !== undefined
    ? String(rootArg || '')
    : String((S.status && S.status.root) || '');
  if (!root) return Promise.resolve();
  return PDC.api('/api/procs').then((j) => {
    if (j && j.ok && Array.isArray(j.processes)) {
      const ws = workspaceState(root);
      ws.procs = j.processes;
      const run = activeRun(root);
      if (run) run.procs = j.processes;
      notifyWorkspace(root);
    }
  }, () => {});
}

function startRunnerCommand(cmd, timeoutSec) {
  const startRoot = String((S.status && S.status.root) || '');
  if (!startRoot) {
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
  const timeout = Math.max(1, Math.min(600, Number(timeoutSec || 60) || 60));
  const ws = workspaceState(startRoot);
  const previous = activeRun(startRoot);
  if (previous) stopPolling(previous);
  const run = {
    id: '',
    root: startRoot,
    running: true,
    command: effective,
    timeout: timeout,
    output: '',
    truncatedChars: 0,
    offset: 0,
    exitCode: null,
    timedOut: false,
    cancelled: false,
    durationMs: 0,
    error: '',
    procs: (ws.procs || []).slice(),
    backgrounded: false,
    jobId: '',
    jobStatus: '',
    thresholdMs: 0,
    timer: 0,
  };
  ws.pending = run;
  ws.activeId = '';
  notifyWorkspace(startRoot);

  PDC.api('/api/runner/start', { command: effective, timeout: timeout }).then((j) => {
    if (ws.pending !== run) return;
    if (!j || !j.ok) {
      run.running = false;
      run.error = (j && j.detail) || PDC.t('gui.runner.start_failed', null, 'Could not start command.');
      PDC.toast(run.error, true);
      notifyWorkspace(startRoot);
      return;
    }
    pushHistory(effective, startRoot);
    // WP-9906 5s async: the backend auto-promoted this command to a managed
    // background job. Accept the job handle defensively (backgrounded flag,
    // job_id/task_id, or an async_job object): with a job id the drawer
    // switches to job-snapshot live-tail polling (/api/runner/job); without
    // one it keeps polling the stream, whose payload may itself carry the
    // backgrounding fields (handled in pollStream).
    const bgJob = (j.async_job && typeof j.async_job === 'object') ? j.async_job : null;
    const bgId = String(j.job_id || j.task_id
      || (bgJob && (bgJob.job_id || bgJob.id)) || '');
    if (j.backgrounded || j.job_id || j.task_id || (bgJob && bgJob.backgrounded)) {
      run.backgrounded = true;
      run.jobStatus = String(j.status || (bgJob && bgJob.status) || 'running');
      run.thresholdMs = Number(j.background_threshold_ms || j.threshold_ms
        || (bgJob && bgJob.threshold_ms) || 0);
      run.command = j.command || run.command;
    }
    if (bgId && (j.backgrounded || !j.id)) {
      run.jobId = bgId;
      ws.runs.set(run.id || run.jobId, run);
      ws.activeId = run.id || run.jobId;
      ws.pending = null;
      notifyWorkspace(startRoot);
      pollJobTail(run);
      return;
    }
    run.id = j.id;
    run.command = j.command || effective;
    ws.runs.set(run.id, run);
    ws.activeId = run.id;
    ws.pending = null;
    notifyWorkspace(startRoot);
    if (run.cancelled) {
      PDC.api('/api/runner/stop', { id: run.id }).then((stopRes) => {
        run.running = false;
        if (stopRes && Array.isArray(stopRes.processes)) {
          run.procs = stopRes.processes;
          ws.procs = stopRes.processes;
        }
        notifyWorkspace(startRoot);
        pollStream(run);
      }, () => {});
      return;
    }
    pollStream(run);
  }, () => {
    if (ws.pending !== run) return;
    run.running = false;
    run.error = PDC.t('gui.runner.start_failed', null, 'Could not start command.');
    notifyWorkspace(startRoot);
  });
}

function stopRunnerCommand() {
  const root = String((S.status && S.status.root) || '');
  const run = activeRun(root);
  if (!run || (!run.id && !run.running)) return;
  if (run.root !== root) return;
  // WP-9906 5s async: a promoted background task cancels through the job
  // endpoint (its descendant tree), not the foreground runner stop.
  if (run.backgrounded && run.jobId) {
    const jobId = run.jobId;
    PDC.api('/api/runner/job/cancel', { id: jobId }).then((j) => {
      run.running = false;
      run.cancelled = true;
      run.jobStatus = (j && j.status) || 'cancelled';
      if (j && j.exit_code != null) run.exitCode = j.exit_code;
      stopPolling(run);
      notifyWorkspace(run.root);
      pollJobTail(run);        // one final tail read
    }, () => {
      run.cancelled = true;
      notifyWorkspace(run.root);
      PDC.toast(PDC.t('gui.runner.cancel_failed', null,
        'Could not cancel the background job.'), true);
    });
    return;
  }
  const runId = run.id;
  if (!runId) {
    run.running = false;
    run.cancelled = true;
    notifyWorkspace(root);
    PDC.api('/api/runner/stop', { id: '' }).then((j) => {
      if (j && Array.isArray(j.processes)) {
        run.procs = j.processes;
        workspaceState(run.root).procs = j.processes;
      }
      notifyWorkspace(run.root);
    }, () => {});
    return;
  }
  PDC.api('/api/runner/stop', { id: runId }).then((j) => {
    if (run.id !== runId) return;
    run.running = false;
    run.cancelled = true;
    if (j && Array.isArray(j.processes)) {
      run.procs = j.processes;
      workspaceState(run.root).procs = j.processes;
    }
    stopPolling(run);
    notifyWorkspace(run.root);
    pollStream(run);
  }, () => {});
}

function reattachRunnerRun(runId, rootArg) {
  const id = String(runId || '').trim();
  const root = rootArg !== undefined
    ? String(rootArg || '')
    : String((S.status && S.status.root) || '');
  if (!id || !root) return null;
  const ws = workspaceState(root);
  let run = ws.runs.get(id);
  if (!run) {
    run = {
      id: id,
      root: root,
      running: true,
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
      procs: (ws.procs || []).slice(),
      backgrounded: false,
      jobId: '',
      jobStatus: '',
      thresholdMs: 0,
      timer: 0,
    };
    ws.runs.set(id, run);
  }
  ws.pending = null;
  ws.activeId = id;
  notifyWorkspace(root);
  pollStream(run);
  return run;
}

function killBgProc(name) {
  const root = String((S.status && S.status.root) || '');
  PDC.api('/api/procs', { action: 'stop', name: name }).then((j) => {
    if (j && Array.isArray(j.processes)) {
      workspaceState(root).procs = j.processes;
      const run = activeRun(root);
      if (run) run.procs = j.processes;
      notifyWorkspace(root);
    }
    PDC.toast((j && j.detail) || ('Stopped ' + name), !(j && j.ok));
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
  const root = String((S.status && S.status.root) || '');
  const run = activeRun(root);
  if (!run || !run.command) return;
  if (run.root !== root) return;
  const safeCommand = redactCommandForHandoff(run.command);
  const parts = [
    'Fix this crash.', '',
    'Command: ' + safeCommand,
    'Exit code: ' + (run.exitCode == null ? '?' : run.exitCode),
  ];
  if (run.timedOut) parts.push('The command timed out.');
  if (run.truncatedChars > 0) {
    parts.push('Note: Output was truncated (' + run.truncatedChars + ' earlier characters discarded; showing tail).');
  }
  if (run.output) parts.push('', 'Output:', run.output.slice(-6000));
  parts.push('', 'Reproduce the failing command, find the cause, and fix it. Re-run the command afterwards and report the result.');
  setPromptDraft(parts.join('\n'), 'task');
  PDC.toast('Crash context put in the Task composer.');
}

// WP-9906 5s async: steering for an auto-backgrounded task. Puts the live
// tail plus the job handle into the Task composer so the agent can inspect
// or take over the still-running command without blocking the turn.
function steerBackgroundRun() {
  const root = String((S.status && S.status.root) || '');
  const run = activeRun(root);
  if (!run || !run.command) return;
  if (run.root !== root) return;
  const safeCommand = redactCommandForHandoff(run.command);
  const parts = [
    PDC.t('gui.runner.bg_steer_intro', null,
      'A foreground command was auto-backgrounded and is still running.'), '',
    'Command: ' + safeCommand,
  ];
  if (run.jobId) parts.push(PDC.t('gui.runner.bg_job', null, 'Background job') + ': ' + run.jobId);
  if (run.thresholdMs > 0) {
    parts.push(PDC.t('gui.runner.bg_after', null, 'Auto-backgrounded after')
      + ' ' + Math.round(run.thresholdMs / 1000) + 's');
  }
  if (run.output) parts.push('', PDC.t('gui.runner.bg_tail', null, 'Recent output:'), run.output.slice(-4000));
  parts.push('', PDC.t('gui.runner.bg_steer_ask', null,
    'Check the output so far, then either wait for completion or stop the background task if it is stuck.'));
  setPromptDraft(parts.filter(Boolean).join('\n'), 'task');
  PDC.toast(PDC.t('gui.runner.bg_steer_toast', null,
    'Background task context put in the Task composer.'));
}

function RunnerConsole({ compact }) {
  const [, force] = useState(0);
  const root = String((S.status && S.status.root) || '');
  const ws = workspaceState(root);
  const current = activeRun(root);
  const run = current || EMPTY_RUN;
  const [cmdInput, setCmdInput] = useState(() => S.ws.runCustom || '');
  const [timeoutInput, setTimeoutInput] = useState(() => String((current && current.timeout) || 60));
  const [copied, setCopied] = useState(false);
  const histRef = useRef({ index: -1, saved: '' });
  const preRef = useRef(null);
  const stickRef = useRef(true);

  useEffect(() => {
    scrubLegacyHistory();
    const fn = () => force((x) => x + 1);
    const own = workspaceState(root);
    own.subs.add(fn);
    refreshProcs(root);
    return () => { own.subs.delete(fn); };
  }, [root]);

  useEffect(() => {
    const el = preRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [run.output, run.running, run.id]);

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
      const list = readHistory(root);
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

  const hasResult = !!(current && (current.command || current.output || current.error));
  const statusOk = !run.running && run.exitCode === 0 && !run.timedOut && !run.cancelled && !run.error;
  const activeProcs = ((current && current.procs) || ws.procs || []).filter((p) => p.status === 'running' || !compact);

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
        ${run.running
          ? html`<button type="button" class="small danger" id="runnerStopBtn" onClick=${stopRunnerCommand}>\u25A0 ${PDC.t('gui.stop', null, 'Stop')}</button>`
          : html`<button type="button" class="small primary" id="runnerRunBtn" onClick=${() => startRunnerCommand(cmdInput, timeoutInput)}>\u25B6 ${PDC.t('gui.run', null, 'Run')}</button>`}
        ${compact ? html`<button type="button" class="small" title=${PDC.t('gui.runner.open_drawer', null, 'Open full terminal drawer')}
                onClick=${openRunnerDrawer}>\u2922</button>` : null}
      </div>
      ${hasResult ? html`
        <div class=${'runner-out' + (run.running ? ' running' : (statusOk ? '' : ' failed'))}>
          <div class="runner-out-head">
            <b class=${run.running ? '' : (statusOk ? 'ok' : 'bad')}>
              ${run.running ? PDC.t('gui.runner.running', null, 'RUNNING')
                : run.cancelled ? PDC.t('gui.runner.stopped', null, 'STOPPED')
                : run.timedOut ? PDC.t('gui.runner.timed_out', null, 'TIMED OUT')
                : statusOk ? 'OK \u00B7 exit 0'
                : ('FAILED' + (run.exitCode != null ? ' \u00B7 exit ' + run.exitCode : ''))}
            </b>
            ${run.backgrounded ? html`
              <span class="tag act" title=${PDC.t('gui.runner.bg_title', null,
                'Auto-promoted to a managed background task; the live tail keeps streaming')}>
                ${'\u23F9 ' + PDC.t('gui.runner.backgrounded', null, 'AUTO-BACKGROUNDED')}
                ${run.jobId ? ' \u00B7 ' + run.jobId : ''}
              </span>` : null}
            <span class="muted small-text ellip">${run.command}${run.durationMs ? ' \u00B7 ' + PDC.fmtInt(run.durationMs) + ' ms' : ''}</span>
            <span class="grow"></span>
            ${run.output ? html`
              <button type="button" class="ghost small" onClick=${() => {
                const prefix = run.truncatedChars > 0
                  ? '[Output truncated: ' + run.truncatedChars + ' earlier characters discarded]\n'
                  : '';
                copyText(prefix + run.output);
                setCopied(true);
                setTimeout(() => setCopied(false), 1400);
              }}>${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}</button>
              <button type="button" class="ghost small" onClick=${() => {
                if (!current) return;
                current.output = ''; current.truncatedChars = 0; current.error = '';
                notifyWorkspace(root);
              }}>${PDC.t('gui.clear', null, 'Clear')}</button>` : null}
            ${run.backgrounded ? html`
              <button type="button" class="ghost small" onClick=${steerBackgroundRun}>
                ${'\u270B ' + PDC.t('gui.runner.steer', null, 'Steer')}
              </button>` : null}
            ${!run.running && !statusOk && run.exitCode !== null ? html`
              <button type="button" class="small danger" onClick=${fixRunnerCrash}>\u2691 ${PDC.t('gui.runner.fix', null, 'Fix This Crash')}</button>` : null}
          </div>
          ${run.truncatedChars > 0 ? html`
            <div class="note-box warn runner-trunc-banner" style="margin:6px">
              ${PDC.t('gui.runner.truncated', { chars: PDC.fmtInt(run.truncatedChars) },
                'Output truncated: ' + PDC.fmtInt(run.truncatedChars) + ' earlier characters discarded (showing last ' + PDC.fmtInt(MAX_OUT_CHARS) + ').')}
            </div>` : null}
          ${run.error ? html`<div class="note-box err" style="margin:6px">${run.error}</div>` : null}
          <pre class="runner-pre" ref=${preRef} onScroll=${() => {
            const el = preRef.current;
            if (el) stickRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
          }}>${run.output || (run.running ? PDC.t('gui.runner.waiting', null, 'Waiting for output\u2026') : '')}</pre>
        </div>` : null}
      ${activeProcs.length ? html`
        <div class="runner-procs">
          <div class="runner-procs-head">
            <b>${PDC.t('gui.runner.bg_procs', null, 'Active Background Processes')}</b>
            <span class="muted small-text grow">(${activeProcs.length})</span>
            <button type="button" class="ghost small" onClick=${() => refreshProcs(root)}>\u27F3</button>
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

export { RunnerTabView, openRunnerDrawer, loadRunnerTargets, runnerSrc, fixRunnerCrash, steerBackgroundRun, reattachRunnerRun, isSensitiveCommand, redactCommandForHandoff };
