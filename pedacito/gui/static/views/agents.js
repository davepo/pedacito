// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Background agents, daemon sessions, servers and models drawers.

import { html, render, useEffect, useState } from '../vendor.js';
import { PDC, RT, S, clear, emit, h, stop } from '../app.js';
import { RunControls } from './controls.js';
import { usageDom } from './usage.js';

function _gb(n) { return Number(n || 0).toFixed(1); }


function _gbShort(n) { return String(Math.round(Number(n || 0))); }


function _memText(mem) {
  const v = (mem && mem.vram) || {}, r = (mem && mem.ram) || {};
  return 'VRAM: ' + _gb(v.used_gb) + ' / ' + _gb(v.total_gb) + ' GB | RAM: '
    + _gb(r.used_gb) + ' / ' + _gb(r.total_gb) + ' GB';
}


function _memCompact(mem) {
  const v = (mem && mem.vram) || {}, r = (mem && mem.ram) || {};
  return 'RAM ' + _gbShort(r.used_gb) + '/' + _gbShort(r.total_gb)
    + 'G \u00B7 VRAM ' + _gbShort(v.used_gb) + '/' + _gbShort(v.total_gb) + 'G';
}


function HardwareBadge() {
  useEffect(() => {
    let alive = true;
    let hwInFlight = false;
    let srvInFlight = false;
    // Fast hardware-only poll: fresh RAM/VRAM every 3 s without touching any
    // model server. The in-flight guard keeps a slow answer from stacking
    // requests, and a hidden tab pauses polling entirely.
    const loadHw = () => {
      if (!alive || hwInFlight || document.hidden) return;
      hwInFlight = true;
      PDC.api('/api/hardware').then((j) => {
        hwInFlight = false;
        if (alive && j) PDC.setMemory(j.memory);
      }, () => { hwInFlight = false; });
    };
    // The slower registry poll refreshes the profile picker's disabled
    // states; its memory reading feeds the same store.
    const loadServers = () => {
      if (!alive || srvInFlight || document.hidden) return;
      srvInFlight = true;
      PDC.api('/api/servers').then((j) => {
        srvInFlight = false;
        if (!alive || !j) return;
        PDC.setMemory(j.memory);
        if (j.profile_availability) {
          S.profile_availability = j.profile_availability;
          emit();
        }
      }, () => { srvInFlight = false; });
    };
    // Coming back to the tab: show the current memory immediately instead
    // of waiting out the rest of the poll interval.
    const onVisibility = () => { if (!document.hidden) { loadHw(); loadServers(); } };
    document.addEventListener('visibilitychange', onVisibility);
    loadHw();
    loadServers();
    const hwTimer = setInterval(loadHw, 3000);
    const srvTimer = setInterval(loadServers, 15000);
    return () => {
      alive = false;
      clearInterval(hwTimer);
      clearInterval(srvTimer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);
  const mem = S.memory;
  if (!mem) return null;
  const v = mem.vram || {}, r = mem.ram || {};
  const src = mem.sources || {};
  const cards = (v.cards || []).map((c) => c.card + ' ' + _gb(c.used_gb)
    + '/' + _gb(c.total_gb) + ' GB (' + (c.source || '?') + ')').join('\n');
  return html`<span class="chip" id="hwChip"
      title=${_memText(mem)
        + '\nhardware totals only \u2014 no per-process GPU attribution'
        + '\nRAM source: ' + (src.ram_total_gb || 'unavailable')
        + '\nVRAM source: ' + (src.vram_total_gb || 'unavailable')
        + (cards ? '\n' + cards : '')}
      onClick=${() => serversDialog()}>
    <b>${_memCompact(mem)}</b>
  </span>`;
}


function serversDialog() {
  // One registry row per endpoint: every profile pointing at the same URL
  // shares it. The row is titled after the server itself (kind + host) --
  // naming it after the first profile (s.name) reads like a model sitting
  // unloaded on the server. s.name stays the registry key the actions route
  // by; the profile names ride as a secondary line.
  const KIND_LABELS = {
    lemonade: 'Lemonade', lemond: 'Lemonade', 'llama-server': 'llama.cpp',
    strata: 'Strata', avalon: 'Avalon', 'local-moe': 'Local MoE',
    local: 'Local server', custom: 'Local server',
  };
  function serverTitle(s) {
    const host = String(s.base_url || '')
      .replace(/^[a-z][a-z0-9+.-]*:\/\//i, '').split('/')[0];
    const kind = KIND_LABELS[String(s.kind || '').toLowerCase()]
      || 'Local server';
    return host ? kind + ' \u00b7 ' + host : (s.name || kind);
  }
  const status = h('div', { class: 'muted small-text', style: 'margin-bottom:8px' });
  const list = h('div', {});
  const check = h('input', { type: 'checkbox', checked: !!S.status.auto_evict_servers });

  function setAutoEvict(on) {
    PDC.api('/api/servers/auto-evict', { enabled: on }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not save the setting', true); return; }
      S.status.auto_evict_servers = !!j.auto_evict_servers;
      emit();
      PDC.toast(on ? 'Auto-unload other local servers on switch: on'
                   : 'Auto-unload other local servers on switch: off');
    });
  }
  check.addEventListener('change', () => setAutoEvict(!!check.checked));

  function act(path, payload) {
    status.textContent = 'Working\u2026';
    PDC.api(path, payload).then((j) => {
      PDC.setMemory(j.memory);
      if (j.skipped) {
        status.textContent = j.detail || 'nothing to do';
      } else if (!j.ok) {
        status.textContent = (j.detail || 'the server refused the action');
      } else {
        const verb = path.indexOf('pin') >= 0
          ? (payload.pinned ? 'Pinned ' : 'Unpinned ')
          : (path.indexOf('unload') >= 0 ? 'Unloaded ' : 'Loaded ');
        status.textContent = verb
          + (payload.model || payload.server || 'model')
          + ' \u00B7 ' + _memText(j.memory || {});
        // ROCm/CUDA/OS memory reclamation can lag the load/unload ack: one
        // delayed hardware read shows it without a manual page refresh.
        if (path === '/api/servers/load' || path === '/api/servers/unload') {
          setTimeout(() => {
            PDC.api('/api/hardware').then((h) => PDC.setMemory(h && h.memory),
              () => {});
          }, 1500);
        }
      }
      paint(j);
    }, () => { status.textContent = 'The GUI server did not answer.'; });
  }

  function paint(j) {
    PDC.clear(list);
    if (!j) {
      status.textContent = 'Could not read the server registry.';
      return;
    }
    PDC.setMemory(j.memory);
    if (!j.ok) {
      status.textContent = j.detail || 'Could not read the server registry.';
      // A refused load/unload/pin still answers 502 WITH fresh telemetry:
      // keep the registry visible instead of blanking the dialog.
      if (!(j.servers || []).length) return;
    } else if (!j.detail) {
      status.textContent = j.hardware_label || _memText(j.memory || {});
    }
    const rows = j.servers || [];
    // Store resident models for telemetry: guard null/malformed payloads so a
    // server reporting 2+ resident models never breaks the Telemetry bar.
    const resident = [];
    rows.forEach((s) => {
      const loaded = (Array.isArray(s.all_models_loaded)
        ? s.all_models_loaded : s.loaded_models) || [];
      if (!Array.isArray(loaded)) return;
      loaded.forEach((m) => {
        const id = (m == null) ? '' : String(m).trim();
        if (id && resident.indexOf(id) < 0) resident.push(id);
      });
    });
    S.server_loaded_models = resident;
    if (!rows.length) {
      list.appendChild(h('div', { class: 'tip',
        text: 'No local servers are configured. Add a local profile in Settings \u2192 Profiles.' }));
      return;
    }
    rows.forEach((s) => {
      const loaded = (Array.isArray(s.all_models_loaded)
        ? s.all_models_loaded : s.loaded_models) || [];
      const loading = s.loading_models || [];
      const available = (s.models || []).filter(
        (m) => loaded.indexOf(m) < 0 && loading.indexOf(m) < 0);
      const sel = h('select', { title: 'model to load' });
      available.forEach((m) => sel.appendChild(h('option', { value: m, text: m })));
      const pinSel = h('select', { title: 'loaded model to pin' });
      loaded.forEach((m) => pinSel.appendChild(h('option', { value: m, text: m })));
      const canPin = ['lemonade', 'lemond'].indexOf(
        String(s.kind || '').toLowerCase()) >= 0;
      const loadBtn = h('button', { class: 'small primary', text: 'Load',
        disabled: !available.length,
        onclick: () => act('/api/servers/load',
          { server: s.name, kind: s.kind, model: sel.value }) });
      const unloadBtn = h('button', { class: 'small danger', text: loaded.length > 1 ? 'Eject all' : 'Unload / Eject',
        disabled: !loaded.length,
        onclick: () => act('/api/servers/unload',
          { server: s.name, kind: s.kind,
            model: loaded.length === 1 ? loaded[0] : '' }) });
      list.appendChild(h('div', { class: 'note-box', style: 'margin-bottom:8px' },
        h('div', { class: 'row' },
          h('b', { text: serverTitle(s) }),
          h('span', { class: 'tag' + (s.online ? ' act' : ''), text: s.online ? 'online' : 'offline' }),
          h('span', { class: 'tag', text: s.kind || 'custom' }),
          (j.remote_hardware_unknown && s.remote === true) ? h('span', {
            class: 'tag',
            title: PDC.t('gui.servers.hardware_unknown', null,
              'remote server: hardware unknown'),
            text: PDC.t('gui.servers.hardware_unknown', null,
              'remote server: hardware unknown') }) : null,
          s.auth_required === true ? h('span', {
            class: 'tag warn',
            text: PDC.t('gui.servers.auth_required', null, 'API key required') }) : null,
          h('span', { class: 'grow' }),
          unloadBtn),
        h('div', { class: 'mono small-text', style: 'margin-top:4px', text: s.base_url || '' }),
        s.auth_required === true ? h('div', {
          class: 'small-text auth-hint', style: 'margin-top:2px',
          text: PDC.t('gui.servers.auth_hint', null, 'Set api_key or STRATA_API_KEY in Settings -> Profiles to load/unload models') }) : null,
        (s.profiles && s.profiles.length) ? h('div', {
          class: 'muted small-text', style: 'margin-top:2px',
          title: s.profiles.join(', '),
          text: 'profiles: ' + s.profiles.slice(0, 3).join(', ')
            + (s.profiles.length > 3
               ? ' + ' + (s.profiles.length - 3) + ' more' : '') }) : null,
        h('div', { class: 'small-text', style: 'margin-top:4px',
          text: loaded.length ? 'resident: ' + loaded.join(', ')
            : (loading.length ? 'loading: ' + loading.join(', ')
                              : 'no model resident') }),
        (canPin && loaded.length) ? h('div', { class: 'row', style: 'margin-top:6px' },
          pinSel,
          (loaded.length > 1) ? h('button', { class: 'small danger', text: 'Unload',
            title: 'unload this resident model',
            onclick: () => act('/api/servers/unload',
              { server: s.name, kind: s.kind, model: pinSel.value }) }) : null,
          h('button', { class: 'small', text: 'Pin',
            title: 'prevent Lemonade from evicting this model',
            onclick: () => act('/api/servers/pin',
              { server: s.name, kind: s.kind, model: pinSel.value, pinned: true }) }),
          h('button', { class: 'small', text: 'Unpin',
            title: 'allow Lemonade to evict this model again',
            onclick: () => act('/api/servers/pin',
              { server: s.name, kind: s.kind, model: pinSel.value, pinned: false }) })) : null,
        (available.length || !s.online) ? h('div', { class: 'row', style: 'margin-top:6px' },
          sel, loadBtn) : null));
    });
  }

  function refresh() {
    status.textContent = 'Probing local servers\u2026';
    PDC.api('/api/servers').then(paint,
      () => { status.textContent = 'The GUI server did not answer.'; });
  }

  const body = h('div', {},
    status,
    list,
    h('label', { class: 'chk', style: 'display:block;margin-top:10px' },
      check, ' Auto-unload other local servers on switch'),
    h('div', { class: 'muted small-text', style: 'margin-top:6px',
      text: 'Before a run, resident models on other configured local servers are unloaded and VRAM/RAM is polled briefly. A sleeping server is never touched.' }),
    h('div', { class: 'muted small-text', style: 'margin-top:6px',
      text: 'Load / unload acts on the server itself (Lemonade: POST /v1/load, /v1/unload) \u2014 it creates no profile and switches nothing. The dropdown is the live catalog the server reports, including models no profile references; running a model still needs a profile pointing at this server with that model id.' }));
  PDC.modal('Servers & memory', body,
    [{ label: 'Refresh', onclick: () => { refresh(); return false; } },
     { label: 'Close' }], { wide: true });
  refresh();
}


function procsDialog() {
  // Workspace-backed: background servers live under the scratchpad when no
  // project is open.
  const body = h('div', {});
  const list = h('div', {});
  const logs = h('pre', { class: 'diffwrap', style: 'max-height:32vh;overflow:auto;margin:10px 0 0' });
  const command = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'npm run dev  (or: python -m http.server 8000)' });
  const name = h('input', { type: 'text', placeholder: 'name (optional)', style: 'width:150px' });
  const status = h('span', { class: 'muted small-text grow' });
  const start = h('button', { class: 'primary', text: 'Start server', onclick: () => {
    const cmd = (command.value || '').trim();
    if (!cmd) { PDC.toast('Type a command first.', true); return; }
    start.disabled = true; status.textContent = 'Starting\u2026';
    PDC.api('/api/procs', { action: 'start', command: cmd, name: (name.value || '').trim() })
      .then((j) => {
        start.disabled = false;
        if (!j.ok) { status.textContent = j.detail || 'could not start it'; return; }
        command.value = '';
        name.value = '';
        status.textContent = j.process.name + ' [' + j.process.status + ']'
          + (j.process.url ? '  ' + j.process.url : '');
        paint(j);
      });
  } });
  function paint(j) {
    PDC.clear(list);
    if (!j || !j.ok) { status.textContent = (j && j.detail) || 'Could not read the registry.'; return; }
    const rows = j.processes || [];
    if (!rows.length) { list.appendChild(h('div', { class: 'tip', text: 'No background servers. Start one above.' })); return; }
    rows.forEach((p) => {
      const live = p.status === 'running';
      list.appendChild(h('div', { class: 'note-box', style: 'margin-bottom:8px' },
        h('div', { class: 'row' },
          h('b', { text: p.name }),
          h('span', { class: 'tag' + (live ? ' act' : ''), text: p.status || '?' }),
          h('span', { class: 'muted small-text', text: 'pid ' + (p.pid || 0) }),
          p.url ? h('span', { class: 'tag', text: p.url }) : null,
          h('span', { class: 'grow' }),
          h('button', { class: 'small', text: 'Logs', onclick: () => {
            PDC.api('/api/procs', { action: 'logs', name: p.name, tail: 6000 })
              .then((x) => { logs.textContent = x.logs || x.detail || '(no output)'; });
          } }),
          h('button', { class: 'small danger', text: 'Stop', disabled: !live, onclick: () => {
            PDC.api('/api/procs', { action: 'stop', name: p.name }).then((x) => {
              PDC.toast(x.detail || 'stopped'); paint(x);
            });
          } })),
        h('div', { class: 'mono small-text', style: 'margin-top:4px', text: p.command || '' })));
    });
  }
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, command, name, start));
  body.appendChild(status);
  body.appendChild(list);
  body.appendChild(logs);
  PDC.modal('Background servers', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/procs').then(paint, () => { status.textContent = 'The GUI server did not answer.'; });
}


const AGENT_ACTIVE = ['running', 'waiting_permission'];
const CHILD_ACTIVE = ['queued', 'loading', 'running', 'waiting'];
const CHILD_RETRYABLE = ['failed', 'cancelled'];
// WP-91103A Slice 4B: `interrupted` joins the terminal set — a parent that
// ends (finish/error/cancel) leaves any surviving child card honest about it.
const CHILD_TERMINAL = ['review', 'done', 'failed', 'cancelled', 'interrupted'];
// Subagent cards only ever end in these four (WP-91103A Slice 4B contract).
const SUBAGENT_TERMINAL = ['done', 'failed', 'interrupted', 'cancelled'];

function isChildAgent(a) {
  return !!(a && (a.kind === 'subagent' || a.child_id));
}

function childStatusLabel(st) {
  const s = String(st || 'running').toLowerCase();
  const es = PDC.lang === 'es';
  const map = es ? {
    queued: 'en cola',
    loading: 'cargando',
    running: 'en curso',
    waiting: 'en espera',
    review: 'revision',
    done: 'terminada',
    failed: 'fallida',
    cancelled: 'cancelada',
    interrupted: 'interrumpida',
  } : {
    queued: 'queued',
    loading: 'loading',
    running: 'running',
    waiting: 'waiting',
    review: 'review',
    done: 'done',
    failed: 'failed',
    cancelled: 'cancelled',
    interrupted: 'interrupted',
  };
  return map[s] || s;
}

function childStatusTagClass(st) {
  const s = String(st || 'running').toLowerCase();
  if (s === 'running' || s === 'done') return 'tag agent-' + s + (s === 'running' ? ' act' : '');
  if (s === 'waiting' || s === 'loading' || s === 'review') return 'tag warn agent-' + s;
  if (s === 'failed' || s === 'cancelled' || s === 'interrupted') return 'tag err agent-' + s;
  return 'tag agent-' + s;
}

function inspectUsageDialog(a) {
  const cid = String((a && (a.child_id || a.session_id)) || '');
  if (!cid) return;
  PDC.api('/api/sessions/' + encodeURIComponent(cid) + '/usage?scope=session&refresh=1')
    .then((j) => {
      if (!j || !j.ok || !j.report) throw new Error((j && j.detail) || 'Usage evidence unavailable');
      PDC.modal(PDC.t('gui.usage.title', { id: cid }, 'Usage evidence'),
        usageDom(j.report, { detail: true }), [{ label: 'Close' }], { wide: true });
    }).catch((e) => PDC.toast(String(e && e.message || e), true));
}


function inspectChildDialog(a, onRefresh) {
  const cid = String((a && (a.child_id || a.session_id)) || '');
  if (!cid) return;
  const es = PDC.lang === 'es';
  const fallback = es ? 'No se pudo inspeccionar el subagente.' : 'Could not inspect child agent.';
  PDC.api('/api/agents/' + encodeURIComponent(cid)).then((j) => {
    if (!j || !j.ok || !j.agent) {
      PDC.toast((j && j.detail) || fallback, true);
      return;
    }
    const ag = j.agent;
    const turns = Array.isArray(j.turns) ? j.turns : [];
    const st = String(ag.status || ag.state || 'running').toLowerCase();
    const files = ag.files_touched || ag.changed_files || [];
    const checks = Array.isArray(ag.checks) ? ag.checks : [];
    const steps = Array.isArray(ag.steps) ? ag.steps : [];
    const tok = (ag.tokens && ag.tokens.total) || ((ag.tokens_in || 0) + (ag.tokens_out || 0));
    const costText = ag.cost_display || (ag.cost_usd != null
      ? '$' + Number(ag.cost_usd).toFixed(6) + ' [provisional]' : 'unknown');
    const body = h('div', { class: 'child-inspect-body' },
      h('div', { class: 'row', style: 'gap:6px;margin-bottom:8px;flex-wrap:wrap' },
        h('span', { class: 'mono', text: cid }),
        h('span', { class: 'tag', text: ag.role || 'explore' }),
        ag.model ? h('span', { class: 'tag', text: ag.model }) : null,
        ag.profile ? h('span', { class: 'tag', text: ag.profile }) : null,
        h('span', { class: 'tag', text: ag.is_hosted ? (es ? 'alojado' : 'hosted') : 'local' }),
        h('span', { class: childStatusTagClass(st), text: childStatusLabel(st) })),
      ag.brief ? h('div', { class: 'note-box small-text', style: 'margin-bottom:8px' },
        h('b', { text: (es ? 'Encargo: ' : 'Brief: ') }),
        ag.brief) : null,
      ag.role === 'verifier' ? h('div', { class: 'muted small-text', style: 'margin-bottom:6px',
        text: ag.independent_verification
          ? (es ? 'Verificacion independiente entre familias.' : 'Independent cross-family verification.')
          : (es ? 'No es verificacion independiente (misma familia o respaldo del padre).' : 'Not independent verification (same family or parent fallback).') }) : null,
      h('div', { class: 'muted small-text', style: 'margin-bottom:8px',
        text: (es ? 'Coste: ' : 'Cost: ') + costText
          + ' \u00b7 ' + PDC.fmtInt(tok) + ' tokens'
          + (ag.duration_s ? ' \u00b7 ' + Number(ag.duration_s).toFixed(1) + 's' : '')
          + (ag.worktree_branch ? ' \u00b7 branch ' + ag.worktree_branch : '') }),
      ag.usage_evidence || ag.usage_report ? usageDom(ag.usage_evidence || ag.usage_report, { compact: true }) : null,
      ag.swap ? h('div', { class: 'note-box small-text', style: 'margin-bottom:8px',
        text: (es ? 'Cambio de modelo: ' : 'Model swap: ')
          + (ag.swap.from_state || '?') + ' -> ' + (ag.swap.to_state || '?')
          + (ag.swap.unloaded_model ? ' (' + ag.swap.unloaded_model + ' -> ' + (ag.swap.loaded_model || '-') + ')' : '')
          + (ag.swap.kv_saved ? ' \u00b7 KV saved' : '')
          + (ag.swap.kv_restored ? ' \u00b7 KV restored' : '') }) : null,
      ag.conflict ? h('div', { class: 'note-box err small-text', style: 'margin-bottom:8px' },
        h('b', { text: (es ? 'Conflicto (' : 'Conflict (') + (ag.conflict.conflict_kind || 'conflict') + '): ' }),
        ag.conflict.resolution_hint || '',
        ag.conflict.recoverable_patch_path ? h('div', { class: 'mono', style: 'margin-top:4px',
          text: (es ? 'Parche recuperable: ' : 'Recoverable patch: ') + ag.conflict.recoverable_patch_path }) : null) : null,
      ag.error ? h('div', { class: 'note-box err small-text', style: 'margin-bottom:8px', text: ag.error }) : null,
      ag.digest_preview ? h('div', { class: 'note-box small-text', style: 'margin-bottom:8px;white-space:pre-wrap' },
        h('b', { text: (es ? 'Resultado: ' : 'Result: ') }),
        ag.digest_preview) : null,
      files.length ? h('div', { style: 'margin-bottom:8px' },
        h('div', { class: 'muted small-text', text: (es ? 'Archivos tocados (' : 'Touched files (') + files.length + ')' }),
        h('ul', { class: 'agent-files' }, files.map((f) => h('li', { class: 'mono', text: f })))) : null,
      checks.length ? h('div', { style: 'margin-bottom:8px' },
        h('div', { class: 'muted small-text', text: es ? 'Verificaciones' : 'Checks' }),
        h('ul', { class: 'agent-files' }, checks.map((c) => h('li', {
          class: 'mono',
          text: (c.ok ? '\u2713 ' : '\u2717 ') + (c.command || '') })))) : null,
      steps.length ? h('div', { style: 'margin-bottom:8px' },
        h('div', { class: 'muted small-text', text: es ? 'Pasos recientes' : 'Recent steps' }),
        h('ul', { class: 'agent-files' }, steps.map((s) => h('li', {
          class: 'mono',
          text: '#' + (s.step_index || '?') + ' [' + (s.action || 'step') + '] ' + (s.summary || '') })))) : null,
      turns.length ? h('div', { style: 'margin-bottom:8px' },
        h('div', { class: 'muted small-text', text: es ? 'Historial de turnos' : 'Turn history' }),
        h('ul', { class: 'agent-files' }, turns.map((t) => h('li', {
          text: (t.role || 'user') + ': ' + String(t.content || '').slice(0, 240) })))) : null);
    const buttons = [];
    if (CHILD_ACTIVE.indexOf(st) >= 0) {
      buttons.push({
        label: es ? 'Cancelar hijo' : 'Cancel child',
        danger: true,
        onclick: () => {
          PDC.api('/api/agents/' + encodeURIComponent(cid) + '/cancel', {}).then((res) => {
            if (res && res.ok) PDC.toast(es ? 'Hijo cancelado.' : 'Child cancelled.');
            else PDC.toast((res && res.detail) || fallback, true);
            if (onRefresh) onRefresh();
          });
        },
      });
    }
    if (CHILD_RETRYABLE.indexOf(st) >= 0) {
      buttons.push({
        label: es ? 'Reintentar' : 'Retry',
        primary: true,
        onclick: () => {
          PDC.api('/api/agents/' + encodeURIComponent(cid) + '/retry', {}).then((res) => {
            if (res && res.ok) PDC.toast(es ? 'Reintentando hijo.' : 'Retrying child.');
            else PDC.toast((res && res.detail) || fallback, true);
            if (onRefresh) onRefresh();
          });
        },
      });
    }
    if (CHILD_TERMINAL.indexOf(st) >= 0) {
      buttons.push({
        label: es ? 'Continuar…' : 'Follow-up…',
        onclick: () => {
          PDC.prompt(
            es ? 'Seguimiento para ' + cid : 'Follow-up for ' + cid,
            '',
            es ? 'Enviar' : 'Send',
            es ? 'p. ej., revisa también las pruebas unitarias' : 'e.g. also check the edge cases in tests'
          ).then((msg) => {
            if (!msg) return;
            PDC.api('/api/agents/' + encodeURIComponent(cid) + '/followup', { message: msg }).then((res) => {
              if (res && res.ok) PDC.toast(es ? 'Seguimiento enviado.' : 'Follow-up started.');
              else PDC.toast((res && res.detail) || fallback, true);
              if (onRefresh) onRefresh();
            });
          });
        },
      });
    }
    buttons.push({ label: es ? 'Cerrar' : 'Close' });
    PDC.modal((es ? 'Subagente ' : 'Child ') + cid, body, buttons, { wide: true });
  }, () => PDC.toast(fallback, true));
}


// ---------------------------------------------------------------------------
// WP-91103A Slice 4B: nested subagent cards.
// A compact expandable card per subagent under its parent: role, profile,
// model, branch, live activity label, turns, a ticking elapsed clock,
// tokens and cost, plus Inspect / Pop-out / Retry / Cancel. Rendered by the
// chat's live inline tree (scope 'chat', bound to the parent run) and by the
// agents pop-out (scope 'registry', the daemon list is authoritative there).
// ---------------------------------------------------------------------------

function subagentParentLive() {
  const s = S.status || {};
  const j = s.job;
  if (!j || j.cancelled) return false;
  if (s.terminal_status) return false;
  if (RT.lastEndedJob) return false;
  return true;
}

function subagentStatusLabel(st) {
  const s = String(st || '').toLowerCase();
  if (s === 'running') return PDC.t('gui.subagent.status_running', null, 'Running');
  if (s === 'done') return PDC.t('gui.subagent.status_done', null, 'Done');
  if (s === 'failed') return PDC.t('gui.subagent.status_failed', null, 'Failed');
  if (s === 'interrupted') return PDC.t('gui.subagent.status_interrupted', null, 'Interrupted');
  return childStatusLabel(s);
}

function subagentStatusClass(st) {
  const s = String(st || '').toLowerCase();
  if (s === 'done') return 'subagent-pill st-ok';
  if (s === 'failed' || s === 'cancelled' || s === 'canceled' || s === 'interrupted') {
    return 'subagent-pill st-err';
  }
  if (s === 'review') return 'subagent-pill st-review';
  return 'subagent-pill st-running';
}

function fmtElapsedSec(sec) {
  const n = Number(sec);
  if (!Number.isFinite(n) || n < 0) return '';
  const total = Math.floor(n);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (v) => (v < 10 ? '0' + v : String(v));
  return h ? h + ':' + pad(m) + ':' + pad(s) : m + ':' + pad(s);
}

// Ticks once a second while a card is live so the elapsed clock moves without
// touching the global store (no emit storms from one card).
function useSubagentTick(active) {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active) return undefined;
    const t = setInterval(() => setTick((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, [active]);
}

function openSubagentPopout(cid) {
  // PDC.popout('agent') is the sanctioned agents pop-out (native window on
  // desktop, /?view=agent&popout=1 in a browser).
  try {
    PDC.popout('agent', PDC.t('gui.subagent.card_title', { id: cid }, 'Subagent ' + cid));
  } catch (e) {
    if (cid) inspectChildDialog({ child_id: cid });
  }
}

// Optimistic Retry: the card drops its `running` badge and its Cancel action
// immediately; only a fresh subagent_start event makes it live again.
function markSubagentRetrying(cid) {
  const id = String(cid || '');
  if (!id) return;
  if (!S.ui.subagentRetrying || typeof S.ui.subagentRetrying !== 'object') {
    S.ui.subagentRetrying = {};
  }
  S.ui.subagentRetrying[id] = true;
  if (S.ui.subagentCancelReq && S.ui.subagentCancelReq[id]) delete S.ui.subagentCancelReq[id];
  const live = (S.ui.liveSubagentEvents && S.ui.liveSubagentEvents[id]) || null;
  if (live && typeof live === 'object') {
    live.status = 'queued';
    live.retry_pending = true;
    live.cancel_requested = false;
  }
  emit();
}

// Optimistic Cancel: hide the Cancel action at once; the status pill stays
// honest (still running) until the daemon answers.
function markSubagentCancel(cid) {
  const id = String(cid || '');
  if (!id) return;
  if (!S.ui.subagentCancelReq || typeof S.ui.subagentCancelReq !== 'object') {
    S.ui.subagentCancelReq = {};
  }
  S.ui.subagentCancelReq[id] = true;
  const live = (S.ui.liveSubagentEvents && S.ui.liveSubagentEvents[id]) || null;
  if (live && typeof live === 'object') live.cancel_requested = true;
  emit();
}

function retryChildAgent(cid) {
  const id = String(cid || '');
  if (!id) return;
  markSubagentRetrying(id);
  PDC.api('/api/agents/' + encodeURIComponent(id) + '/retry', {}).then((res) => {
    if (res && res.ok) {
      PDC.toast(PDC.t('gui.subagent.retry', null, 'Retry') + ': ' + id);
    } else {
      if (S.ui.subagentRetrying) delete S.ui.subagentRetrying[id];
      const live = (S.ui.liveSubagentEvents && S.ui.liveSubagentEvents[id]) || null;
      if (live && typeof live === 'object') {
        delete live.retry_pending;
        live.status = 'failed';
      }
      emit();
      PDC.toast((res && res.detail) || 'Could not retry that subagent.', true);
    }
  }, () => {
    if (S.ui.subagentRetrying) delete S.ui.subagentRetrying[id];
    emit();
    PDC.toast(PDC.t('gui.agents.action_failed', null,
      'Could not reach the daemon for that action.'), true);
  });
}

function cancelChildAgent(cid) {
  const id = String(cid || '');
  if (!id) return;
  markSubagentCancel(id);
  PDC.api('/api/agents/' + encodeURIComponent(id) + '/cancel', {}).then((res) => {
    if (res && res.ok) PDC.toast(PDC.t('gui.agents.cancelled', null, 'Cancel requested.'));
    else PDC.toast((res && res.detail) || PDC.t('gui.agents.action_failed', null,
      'Could not reach the daemon for that action.'), true);
  }, () => PDC.toast(PDC.t('gui.agents.action_failed', null,
    'Could not reach the daemon for that action.'), true));
}

// WP-91103B Defect 6: a subagent card title summarizes the worker's task
// brief -- never an unrelated harness/tool label (`tool_call`, `finish`, raw
// `task` metadata, ...). Empty or generic briefs fall back to a localized
// neutral line instead of echoing unrelated tool vocabulary.
function subagentBriefText(sub) {
  const raw = String((sub && (sub.brief || sub.task)) || '')
    .replace(/[\r\n\t]+/g, ' ').replace(/\s+/g, ' ').trim();
  const generic = /^(task|tasks|subtask|tool_call|toolcall|finish|finished|done|ok|build|run|step|subagent|worker|agent|child|-|--|none|n\/a)$/i;
  if (!raw || generic.test(raw.replace(/[.]+$/, '').trim())) {
    return PDC.t('gui.subagent.no_brief', null, 'Working on the delegated brief');
  }
  return raw.slice(0, 120);
}

function subagentCardState(sub, scope) {
  const cid = String((sub && (sub.child_id || sub.session_id)) || '');
  let st = String((sub && (sub.status || sub.state)) || 'running').toLowerCase();
  if (st === 'canceled') st = 'cancelled';
  const retrying = !!(S.ui.subagentRetrying && S.ui.subagentRetrying[cid]);
  // A retry never shows a `running` badge until the daemon confirms a start.
  if (retrying) st = 'queued';
  const cancelReq = !!(S.ui.subagentCancelReq && S.ui.subagentCancelReq[cid])
    || !!(sub && sub.cancel_requested);
  if (scope !== 'registry' && !subagentParentLive()
      && SUBAGENT_TERMINAL.indexOf(st) < 0 && st !== 'review') {
    st = 'interrupted';   // parent ended: no card keeps `running` or a Cancel
  }
  return { cid, st, retrying, cancelReq };
}

function SubagentCard(props) {
  const sub = (props && props.sub) || {};
  const scope = String((props && props.scope) || 'chat');
  const state = subagentCardState(sub, scope);
  const cid = state.cid;
  if (!cid) return null;
  if (!S.ui.subagentCardsOpen || typeof S.ui.subagentCardsOpen !== 'object') {
    S.ui.subagentCardsOpen = {};
  }
  const open = !!S.ui.subagentCardsOpen[cid];
  const st = state.st;
  // A retrying card is not live yet: no running badge and no Cancel action
  // until the daemon confirms the fresh subagent_start.
  const active = !state.retrying && CHILD_ACTIVE.indexOf(st) >= 0;
  const terminal = SUBAGENT_TERMINAL.indexOf(st) >= 0;
  useSubagentTick(active && !state.cancelReq);
  const steps = Array.isArray(sub.steps) ? sub.steps : [];
  const lastStep = steps.length ? steps[steps.length - 1] : null;
  const activity = String(sub.activity || sub.tool || '').trim()
    || (lastStep ? (String(lastStep.action || 'step')
      + (lastStep && lastStep.summary ? ': ' + lastStep.summary : '')) : '');
  const turns = Array.isArray(sub.turns) ? sub.turns.length
    : Number(sub.turns || sub.turn_count || 0);
  const startedAt = Number(sub.started_at || sub.started_ts || 0);
  const updatedAt = Number(sub.updated_at || sub.updated_ts || 0)
    || (active ? Date.now() / 1000 : 0);
  const elapsed = (startedAt && updatedAt > startedAt)
    ? fmtElapsedSec(updatedAt - startedAt) : '';
  const tokens = typeof sub.tokens === 'number' ? sub.tokens
    : (sub.tokens && sub.tokens.total) || Number((sub.tokens_in || 0) + (sub.tokens_out || 0));
  const costText = sub.cost_display || (sub.cost_usd != null
    ? '$' + Number(sub.cost_usd).toFixed(4) : '\u2014');
  // SSE-driven job.subagents rows may carry `branch` instead of `worktree_branch`.
  const branch = String(sub.worktree_branch || sub.branch || '').trim();
  // Thinking level suffix: requested level, and when the daemon reports a
  // different effective level, show both (`deepseek-flash · high (on)`).
  const requested = String(sub.thinking_level || '').trim().toLowerCase();
  const effective = String(sub.thinking_effective || '').trim().toLowerCase();
  const thinkingOmitted = !requested || requested === 'default' || requested === 'unset';
  const thinkingSuffix = thinkingOmitted ? ''
    : (effective && effective !== 'default' && effective !== requested)
      ? ' \u00b7 ' + requested + ' (' + effective + ')'
      : ' \u00b7 ' + requested;
  const modelLabel = sub.model ? String(sub.model) + thinkingSuffix : '';
  const briefText = subagentBriefText(sub);
  const title = PDC.t('gui.subagent.card_title', { id: cid }, 'Subagent ' + cid);
  const toggle = () => {
    S.ui.subagentCardsOpen[cid] = !open;
    emit();
  };
  // WP-91103B: live per-child counters -- tokens in/out breakdown, cached
  // input and reasoning (a subset of output, never double-counted) ride in
  // the expanded card when the daemon reports them. Missing counters are
  // omitted, never faked.
  const subNum = (v) => {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
  };
  const tokIn = subNum(sub.tokens_in);
  const tokOut = subNum(sub.tokens_out);
  const subTokObj = (sub.tokens && typeof sub.tokens === 'object') ? sub.tokens : {};
  const cachedTok = subNum(sub.cached_tokens) || subNum(subTokObj.cached);
  const reasoningTok = subNum(sub.reasoning_tokens) || subNum(subTokObj.reasoning);
  const fields = [
    sub.profile ? [PDC.t('gui.subagent.profile', null, 'Profile'), sub.profile] : null,
    modelLabel ? [PDC.t('gui.subagent.model', null, 'Model'), modelLabel] : null,
    branch ? [PDC.t('gui.subagent.branch', null, 'Branch'), branch] : null,
    activity ? [PDC.t('gui.subagent.activity', null, 'Activity'), activity] : null,
    [PDC.t('gui.subagent.turns', null, 'Turns'), String(turns)],
    (tokIn || tokOut) ? [PDC.t('gui.subagent.tokens_io', null, 'Tokens in / out'),
      PDC.fmtInt(tokIn) + ' / ' + PDC.fmtInt(tokOut)] : null,
    cachedTok ? [PDC.t('gui.subagent.cached', null, 'Cached'),
      PDC.fmtInt(cachedTok)] : null,
    reasoningTok ? [PDC.t('gui.subagent.reasoning', null, 'Reasoning'),
      PDC.fmtInt(reasoningTok) + ' ' + PDC.t('gui.subagent.reasoning_subset', null, '(subset of output)')] : null,
    [PDC.t('gui.subagent.tokens', null, 'Tokens'), PDC.fmtInt(tokens)],
    [PDC.t('gui.subagent.cost', null, 'Cost'), costText],
  ].filter(Boolean);
  // Collapsed live cards keep the pulse visible even when folded: compact
  // activity + turns ride along in the header next to the status pill.
  const liveCollapsed = !open && active && !state.cancelReq;
  return html`
    <div class=${'subagent-card st-' + st + (state.cancelReq ? ' cancelling' : '')}
         data-child-id=${cid} data-status=${st} aria-label=${title}>
      <div class="subagent-card-head">
        <button type="button" class="subagent-card-toggle" aria-expanded=${open ? 'true' : 'false'}
                title=${title} onClick=${toggle}>
          <span class="subagent-card-chevron" aria-hidden="true">\u25B8</span>
          <span class="tag">${sub.role || 'subagent'}</span>
          <span class="subagent-card-title">${briefText}</span>
          <span class="subagent-card-id" title=${cid}>${cid}</span>
          ${modelLabel ? html`<span class="subagent-card-model"
              data-thinking-level=${thinkingOmitted ? null : requested}
              data-thinking-effective=${effective || null}>${modelLabel}</span>` : null}
          <span class=${subagentStatusClass(st)}>${subagentStatusLabel(st)}</span>
          ${elapsed ? html`<span class="subagent-card-elapsed"
              title=${PDC.t('gui.subagent.elapsed', null, 'Elapsed')}>${elapsed}</span>` : null}
          ${liveCollapsed && activity ? html`<span class="subagent-card-live-activity"
              title=${activity}>${activity}</span>` : null}
          ${liveCollapsed && turns > 0 ? html`<span class="subagent-card-live-turns"
              title=${PDC.t('gui.subagent.turns', null, 'Turns')}
              >${PDC.t('gui.subagent.turns', null, 'Turns')} ${turns}</span>` : null}
        </button>
        <span class="subagent-card-actions">
          <button type="button" class="ghost small"
                  title=${PDC.t('gui.subagent.inspect', null, 'Inspect')}
                  onClick=${() => inspectChildDialog(sub)}>${PDC.t('gui.subagent.inspect', null, 'Inspect')}</button>
          <button type="button" class="ghost small"
                  title=${PDC.t('gui.subagent.popout', null, 'Pop out')}
                  onClick=${() => openSubagentPopout(cid)}>${PDC.t('gui.subagent.popout', null, 'Pop out')}</button>
          ${terminal && !state.retrying ? html`
            <button type="button" class="small subagent-retry-btn" data-child-id=${cid}
                    title=${PDC.t('gui.subagent.retry', null, 'Retry')}
                    onClick=${() => retryChildAgent(cid)}>${PDC.t('gui.subagent.retry', null, 'Retry')}</button>` : null}
          ${active && !state.cancelReq ? html`
            <button type="button" class="small danger subagent-cancel-btn" data-child-id=${cid}
                    title=${PDC.t('gui.subagent.cancel', null, 'Cancel')}
                    onClick=${() => cancelChildAgent(cid)}>${PDC.t('gui.subagent.cancel', null, 'Cancel')}</button>` : null}
        </span>
      </div>
      ${open ? html`
        <div class="subagent-card-body">
          <div class="subagent-card-meta">
            ${fields.map((f) => html`
              <span class="subagent-field" key=${f[0]}>
                <span class="subagent-field-label">${f[0]}</span>
                <span class="subagent-field-value">${f[1]}</span>
              </span>`)}
          </div>
          ${(props && props.conflictSlot) ? html`
            <div class="subagent-card-conflict">${props.conflictSlot}</div>` : null}
          ${sub.error ? html`<div class="note-box err small-text">${sub.error}</div>` : null}
          ${sub.digest_preview && !sub.error ? html`<div class="muted small-text">${sub.digest_preview}</div>` : null}
        </div>` : null}
    </div>`;
}


// Pedacito-owned git worktrees of this project: diff, merge or cherry-pick back
// into the main checkout, delete, and prune orphans. Each click is one request;
// the server re-checks every refusal (dirty main repo, secrets, conflicts).
// Loaded when the drawer opens, not on the 3 s poll: each refresh runs git.
function worktreesSection() {
  const enc = (n) => encodeURIComponent(n);
  const fallback = PDC.t('gui.worktrees.fail', null, 'Could not reach the GUI server for that action.');
  const note = h('div', { class: 'muted small-text', style: 'margin-bottom:6px' });
  const list = h('div', { class: 'agent-list' });
  const pruneBtn = h('button', { class: 'small',
    title: PDC.t('gui.worktrees.prune_title', null, 'remove worktrees whose session has ended and that have no uncommitted changes'),
    text: PDC.t('gui.worktrees.prune', null, 'Prune orphaned'),
    onclick: () => prune() });
  const wrap = h('div', { style: 'margin-top:14px' },
    h('div', { class: 'row', style: 'margin-bottom:6px' },
      h('b', { text: PDC.t('gui.worktrees.title', null, 'Worktrees') }),
      h('span', { class: 'grow' }),
      pruneBtn),
    note, list);

  function refresh() {
    PDC.api('/api/worktrees').then((j) => {
      clear(list);
      if (!j || !j.ok) { note.textContent = (j && j.detail) || fallback; return; }
      const rows = j.worktrees || [];
      note.textContent = rows.length
        ? PDC.t('gui.worktrees.count', { count: rows.length }, rows.length + ' worktree(s) in this project')
        : PDC.t('gui.worktrees.empty', null, 'No Pedacito worktrees in this project.');
      rows.forEach((w) => list.appendChild(rowFor(w)));
    }, () => { note.textContent = fallback; });
  }

  function toastResult(j, okText) {
    if (j && j.ok) { PDC.toast(okText); refresh(); }
    else PDC.toast((j && j.detail) || fallback, true);
  }

  function showDiff(w) {
    PDC.api('/api/worktrees/' + enc(w.name) + '/diff').then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || fallback, true); return; }
      const base = j.base_branch || 'HEAD';
      const files = j.files_changed || [];
      const commits = j.commits || [];
      const parts = [];
      if (commits.length) parts.push(h('ul', { class: 'agent-files' }, commits.map((c) => h('li', { text: c }))));
      if (files.length) parts.push(
        h('div', { class: 'muted small-text', text: PDC.t('gui.worktrees.files', { count: files.length, base: base }, files.length + ' file(s) changed against ' + base) }),
        h('ul', { class: 'agent-files' }, files.map((f) => h('li', { text: f }))));
      if (j.truncated) parts.push(h('div', { class: 'muted small-text', text: PDC.t('gui.worktrees.truncated', null, 'Diff shortened to the first 120 KB.') }));
      parts.push(h('pre', { class: 'diffwrap mono', style: 'max-height:60vh;overflow:auto;white-space:pre;margin:0',
        text: j.diff || PDC.t('gui.worktrees.no_diff', { base: base }, 'No changes against ' + base + '.') }));
      PDC.modal(PDC.t('gui.worktrees.diff_modal', { name: w.name }, 'Diff of worktree ' + w.name), h('div', {}, parts),
        [{ label: 'Close' }], { wide: true });
    }, () => PDC.toast(fallback, true));
  }

  function mergeDialog(w) {
    const strategy = h('select', { title: PDC.t('gui.worktrees.strategy', null, 'how the commits come back') },
      h('option', { value: 'merge', text: 'Merge (--no-ff)' }),
      h('option', { value: 'cherry-pick', text: 'Cherry-Pick' }));
    const del = h('input', { type: 'checkbox' });
    const status = h('div', { class: 'muted small-text', style: 'margin-top:8px',
      text: PDC.t('gui.worktrees.merge_hint', null, 'Refused while the main checkout has uncommitted changes or the diff holds secrets. A conflict is aborted and the main checkout is restored.') });
    const result = h('div', {});
    const body = h('div', {},
      h('div', { class: 'row' }, strategy),
      h('label', { class: 'chk', style: 'display:block;margin-top:10px' },
        del, ' ' + PDC.t('gui.worktrees.delete_after', null, 'Delete worktree after merge')),
      status, result);
    let m = null;
    const run = () => {
      status.textContent = PDC.t('gui.worktrees.working', null, 'Working\u2026');
      clear(result);
      PDC.api('/api/worktrees/' + enc(w.name) + '/merge', {
        strategy: strategy.value, delete_after: !!del.checked,
        allow_secrets: false, target_branch: '' }).then((j) => {
        if (j && j.ok) {
          m.close();
          PDC.toast(PDC.t('gui.worktrees.merged', { count: j.commits_applied || 0, target: j.target_branch || 'HEAD' },
            'Applied ' + (j.commits_applied || 0) + ' commit(s) to ' + (j.target_branch || 'HEAD')
            + (j.deleted_worktree ? ' \u00B7 worktree deleted' : '')));
          refresh();
          return;
        }
        status.textContent = '';
        result.appendChild(h('div', { class: 'note-box err', text: (j && j.detail) || fallback }));
        const files = (j && j.conflict_files) || [];
        if (files.length) result.appendChild(h('ul', { class: 'agent-files' }, files.map((f) => h('li', { text: f }))));
      }, () => { status.textContent = ''; result.appendChild(h('div', { class: 'note-box err', text: fallback })); });
      return false;
    };
    m = PDC.modal(PDC.t('gui.worktrees.merge_title', { name: w.name }, 'Merge worktree ' + w.name),
      body,
      [{ label: 'Cancel' },
       { label: PDC.t('gui.worktrees.merge_go', null, 'Merge'), primary: true, onclick: run }]);
  }

  function deleteWorktree(w) {
    const text = w.dirty
      ? PDC.t('gui.worktrees.delete_dirty', { name: w.name }, 'Worktree ' + w.name + ' has uncommitted changes. Delete it anyway? Those changes are lost.')
      : PDC.t('gui.worktrees.delete_confirm', { name: w.name }, 'Delete worktree ' + w.name + (w.branch ? ' and its branch ' + w.branch : '') + '?');
    PDC.confirm(text, PDC.t('gui.worktrees.delete', null, 'Delete'), true).then((ok) => {
      if (!ok) return;
      PDC.api('/api/worktrees/' + enc(w.name) + '/delete', { force: !!w.dirty, delete_branch: true })
        .then((j) => toastResult(j, PDC.t('gui.worktrees.deleted', { name: w.name }, 'Deleted worktree ' + w.name + '.')),
          () => PDC.toast(fallback, true));
    });
  }

  function prune() {
    pruneBtn.disabled = true;
    PDC.api('/api/worktrees/prune', { dry_run: false, force: false }).then((j) => {
      pruneBtn.disabled = false;
      if (!j || !j.ok) { PDC.toast((j && j.detail) || fallback, true); return; }
      PDC.toast(PDC.t('gui.worktrees.pruned', { removed: (j.removed || []).length },
        'Pruned ' + (j.removed || []).length + ' orphaned worktree(s). Skipped '
        + (j.skipped_active || []).length + ' active, ' + (j.skipped_dirty || []).length
        + ' with changes, ' + (j.skipped_unsafe || []).length + ' unsafe.'));
      refresh();
    }, () => { pruneBtn.disabled = false; PDC.toast(fallback, true); });
  }

  function rowFor(w) {
    return h('div', { class: 'note-box', style: 'margin-bottom:8px' },
      h('div', { class: 'row' },
        h('b', { class: 'mono ellip', text: w.name }),
        h('span', { class: 'tag', text: w.branch || '(detached)' }),
        w.dirty ? h('span', { class: 'tag warn', text: PDC.t('gui.worktrees.dirty', null, 'uncommitted') }) : null,
        h('span', { class: 'grow' })),
      h('div', { class: 'agent-actions' },
        h('button', { class: 'small', text: PDC.t('gui.worktrees.diff', null, 'Diff'),
          title: PDC.t('gui.worktrees.diff_title', null, 'show what this worktree changed against the main checkout'),
          onclick: () => showDiff(w) }),
        h('button', { class: 'small', text: PDC.t('gui.worktrees.merge', null, 'Merge / Cherry-Pick'),
          title: PDC.t('gui.worktrees.merge_title_btn', null, 'bring this worktree back into the main checkout'),
          onclick: () => mergeDialog(w) }),
        h('button', { class: 'small danger', text: PDC.t('gui.worktrees.delete', null, 'Delete'),
          onclick: () => deleteWorktree(w) })));
  }

  return { el: wrap, refresh: refresh };
}


function PopoutAgents() {
  useEffect(() => {
    let alive = true;
    let inFlight = false;
    const poll = () => {
      if (!alive || inFlight || (typeof document !== 'undefined' && document.hidden)) return;
      inFlight = true;
      PDC.api('/api/agents').then((j) => {
        inFlight = false;
        if (!alive || !j || !j.ok) return;
        S.ui.popoutAgents = j.agents || [];
        emit();
      }, () => { inFlight = false; });
    };
    const onVisibility = () => { if (!document.hidden) poll(); };
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
    poll();
    const t = setInterval(poll, 3000);
    return () => {
      alive = false;
      clearInterval(t);
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);
  const es = PDC.lang === 'es';
  const rows = S.ui.popoutAgents || [];
  const childRows = rows.filter(isChildAgent);
  const hasActiveChild = childRows.some((a) => CHILD_ACTIVE.indexOf(String(a.status || a.state || '').toLowerCase()) >= 0);
  const enc = (sid) => encodeURIComponent(sid);
  const act = (sid, verb, payload, okText) => PDC.api('/api/agents/' + enc(sid) + '/' + verb, payload)
    .then((j) => { if (j && j.ok) PDC.toast(okText); else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true); },
      () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true));
  const cancelAllChildren = () => PDC.api('/api/agents/cancel-all', {}).then((j) => {
    if (j && j.ok) PDC.toast(es ? 'Hijos activos cancelados.' : 'Active children cancelled.');
    else PDC.toast((j && j.detail) || (es ? 'No se pudo cancelar.' : 'Could not cancel active children.'), true);
  });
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
      <span class="muted small-text grow">${rows.length ? rows.length + ' session(s)' : ''}</span>
      ${childRows.length ? html`<button class="small danger" disabled=${!hasActiveChild} onClick=${cancelAllChildren}>${es ? 'Cancelar todos' : 'Cancel all'}</button>` : null}
    </div>
    <div class="popout-body">
      ${!rows.length ? html`<div class="tip">${PDC.t('gui.agents.empty', null, 'No live sessions. Background runs appear here while they run; start one with --background.')}</div>` : rows.map((a) => {
        if (isChildAgent(a)) {
          return html`<${SubagentCard} key=${a.child_id || a.session_id} sub=${a} scope="registry" />`;
        }
        const st = a.state || 'idle';
        const prog = a.progress || {};
        const progText = prog.max_steps ? (prog.step || 0) + ' / ' + prog.max_steps : (prog.phase || '');
        const tokens = (a.tokens && a.tokens.total) || 0;
        const costText = a.cost_display || (a.cost_usd != null
          ? '$' + Number(a.cost_usd).toFixed(6) + ' [provisional]' : 'unknown');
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
              ${' \u00b7 ' + costText}
            </div>
            ${a.error ? html`<div class="note-box err">${a.error}</div>` : null}
            ${files.length ? html`<ul class="agent-files">${files.slice(0, 20).map((f) => html`<li key=${f}>${f}</li>`)}</ul>` : null}
            <div class="agent-actions">
              <button class="small" onClick=${() => act(a.session_id, 'attach', {}, PDC.t('gui.agents.attach_ok', { id: a.session_id }, 'Attached to ' + a.session_id + '.'))}>${PDC.t('gui.agents.attach', null, 'Attach')}</button>
              <${RunControls} agent=${a.session_id} />
              <button class="small" onClick=${() => showDiff(a)}>${PDC.t('gui.agents.diff', null, 'Diff')}</button>
              <button class="small" onClick=${() => inspectUsageDialog(a)}>${PDC.t('gui.usage.title', null, 'Usage evidence')}</button>
            </div>
          </div>`;
      })}
    </div>`;
}


function agentsDialog() {
  const es = PDC.lang === 'es';
  const list = h('div', { class: 'agent-list' });
  const status = h('div', { class: 'muted small-text grow' });
  const cancelAllBtn = h('button', {
    id: 'cancelAllAgentsBtn',
    class: 'small danger',
    style: 'display:none',
    text: es ? 'Cancelar todos' : 'Cancel all',
    onclick: () => {
      PDC.api('/api/agents/cancel-all', {}).then((j) => {
        if (j && j.ok) {
          PDC.toast(es ? 'Hijos activos cancelados.' : 'Active children cancelled.');
          poll(true);
        } else {
          PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true);
        }
      }, () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true));
    },
  });
  const popoutBtn = h('button', {
    class: 'small ghost', id: 'agentsPopoutBtn',
    title: PDC.t('gui.popout.agent', null, 'Pop out Agents'),
    'aria-label': PDC.t('gui.popout.agent', null, 'Pop out Agents'),
    text: '\u2B08',
    onclick: () => PDC.popout('agent', PDC.t('gui.agents.title', null, 'Agents')),
  });
  const headBar = h('div', { class: 'row', style: 'margin-bottom:8px;align-items:center' },
    status, cancelAllBtn, popoutBtn);
  const wt = worktreesSection();
  const body = h('div', {}, headBar, list, wt.el);
  let timer = null;
  let closed = false;
  let inFlight = false;
  const onVisibility = () => {
    if (typeof document !== 'undefined' && !document.hidden && !closed) poll();
  };
  const stop = () => {
    closed = true;
    if (timer) clearInterval(timer);
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
  };
  const enc = (sid) => encodeURIComponent(sid);
  const act = (a, verb, payload, okText) => PDC.api('/api/agents/' + enc(a.child_id || a.session_id) + '/' + verb, payload)
    .then((j) => {
      if (j && j.ok) { PDC.toast(okText); poll(true); }
      else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true);
    }, () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true));
  const showDiff = (a, j) => {
    const files = j.changed_files || [];
    const pre = h('pre', { class: 'diffwrap mono', style: 'max-height:60vh;overflow:auto;white-space:pre;margin:0',
      text: j.diff || PDC.t('gui.agents.no_diff', null, 'No changes against HEAD.') });
    const note = j.truncated ? h('div', { class: 'muted small-text', text: PDC.t('gui.agents.truncated', null, 'Diff shortened to the first 200 KB.') }) : null;
    const names = files.length ? h('ul', { class: 'agent-files' }, files.map((f) => h('li', { text: f }))) : null;
    PDC.modal(PDC.t('gui.agents.diff_modal', { id: a.session_id }, 'Diff of ' + a.session_id), h('div', {}, names, note, pre),
      [{ label: 'Close' }], { wide: true });
  };
  const controls = (a) => {
    const host = h('div');
    render(html`<${RunControls} agent=${a.session_id} />`, host);
    PDC.modal('Session controls · ' + a.session_id, host, [{ label: 'Close' }],
      { wide: true, onClose: () => render(null, host) });
  };
  const childCard = (a) => {
    const cid = a.child_id || a.session_id || '';
    const st = String(a.status || a.state || 'running').toLowerCase();
    const active = CHILD_ACTIVE.indexOf(st) >= 0;
    const retryable = CHILD_RETRYABLE.indexOf(st) >= 0;
    const terminal = CHILD_TERMINAL.indexOf(st) >= 0;
    const files = a.files_touched || a.changed_files || [];
    const checks = Array.isArray(a.checks) ? a.checks : [];
    const costText = a.cost_display || (a.cost_usd != null
      ? '$' + Number(a.cost_usd).toFixed(6) + ' [provisional]' : 'unknown');
    const tokens = (a.tokens && a.tokens.total) || ((a.tokens_in || 0) + (a.tokens_out || 0));
    const title = a.brief || a.task || PDC.t('gui.agents.no_task', null, '(no task yet)');
    return h('div', { class: 'note-box agent-card child-agent-card', 'data-child-id': cid, 'data-status': st },
      h('div', { class: 'row' },
        h('b', { class: 'ellip', text: title }),
        h('span', { class: 'tag', text: a.role || 'explore' }),
        a.model ? h('span', { class: 'tag', text: a.model }) : null,
        h('span', { class: childStatusTagClass(st), text: childStatusLabel(st) }),
        h('span', { class: 'grow' })),
      h('div', { class: 'muted small-text' },
        h('span', { class: 'mono', text: cid }),
        a.profile ? ' \u00b7 ' + a.profile : '',
        ' \u00b7 ' + (a.is_hosted ? (es ? 'alojado' : 'hosted') : 'local'),
        ' \u00b7 ' + PDC.t('gui.agents.tokens', { count: PDC.fmtInt(tokens) }, PDC.fmtInt(tokens) + ' tokens'),
        ' \u00b7 ' + costText,
        a.duration_s ? ' \u00b7 ' + Number(a.duration_s).toFixed(1) + 's' : ''),
      a.swap ? h('div', { class: 'muted small-text', style: 'margin-top:3px',
        text: (es ? 'Swap: ' : 'Swap: ') + (a.swap.from_state || '?') + ' -> ' + (a.swap.to_state || '?')
          + (a.swap.loaded_model ? ' (' + a.swap.loaded_model + ')' : '') }) : null,
      a.conflict ? h('div', { class: 'note-box err small-text', style: 'margin-top:4px',
        text: (es ? 'Conflicto (' : 'Conflict (') + (a.conflict.conflict_kind || 'conflict') + '): '
          + (a.conflict.resolution_hint || '')
          + (a.conflict.recoverable_patch_path ? ' [' + a.conflict.recoverable_patch_path + ']' : '') }) : null,
      a.error ? h('div', { class: 'note-box err', text: a.error }) : null,
      a.digest_preview && !a.error ? h('div', { class: 'small-text', style: 'margin-top:4px', text: a.digest_preview }) : null,
      checks.length ? h('div', { class: 'muted small-text', style: 'margin-top:4px',
        text: (es ? 'Pruebas: ' : 'Checks: ') + checks.map((c) => (c.ok ? '\u2713 ' : '\u2717 ') + (c.command || '')).join(' · ') }) : null,
      files.length ? h('div', { class: 'muted small-text', style: 'margin-top:4px',
        text: PDC.t('gui.agents.changed', { count: files.length }, 'Changed files (' + files.length + ')') }) : null,
      files.length ? h('ul', { class: 'agent-files' }, files.slice(0, 20).map((f) => h('li', { text: f })),
        files.length > 20 ? h('li', { class: 'muted', text: PDC.t('gui.agents.more_files', { count: files.length - 20 }, '+' + (files.length - 20) + ' more') }) : null) : null,
      h('div', { class: 'agent-actions' },
        h('button', { class: 'small', text: es ? 'Inspeccionar' : 'Inspect',
          onclick: () => inspectChildDialog(a, () => poll(true)) }),
        h('button', { class: 'small danger', disabled: !active,
          title: PDC.picardTitle(PDC.t('gui.agents.cancel', null, 'Cancel')) || null,
          text: PDC.personaLabel('cancel', PDC.t('gui.agents.cancel', null, 'Cancel')),
          onclick: () => act(a, 'cancel', {}, es ? 'Hijo cancelado.' : 'Child cancelled.') }),
        h('button', { class: 'small', disabled: !retryable,
          text: es ? 'Reintentar' : 'Retry',
          onclick: () => act(a, 'retry', {}, es ? 'Reintentando hijo.' : 'Retrying child.') }),
        h('button', { class: 'small', disabled: !terminal,
          text: es ? 'Continuar' : 'Follow-up',
          onclick: () => PDC.prompt(
            es ? 'Seguimiento para ' + cid : 'Follow-up for ' + cid,
            '',
            es ? 'Enviar' : 'Send',
            es ? 'p. ej., revisa también las pruebas' : 'e.g. also verify the edge cases'
          ).then((msg) => {
            if (msg) act(a, 'followup', { message: msg }, es ? 'Seguimiento enviado.' : 'Follow-up started.');
          }) })));
  };
  const card = (a) => {
    if (isChildAgent(a)) return childCard(a);
    const st = a.state || 'idle';
    const active = AGENT_ACTIVE.indexOf(st) >= 0;
    const prog = a.progress || {};
    const progText = prog.max_steps ? (prog.step || 0) + ' / ' + prog.max_steps : (prog.phase || '');
    const tokens = (a.tokens && a.tokens.total) || 0;
    const costText = a.cost_display || (a.cost_usd != null
      ? '$' + Number(a.cost_usd).toFixed(6) + ' [provisional]' : 'unknown');
    const files = a.changed_files || [];
    const attached = (a.attached_clients || []).indexOf('gui') >= 0;
    const title = a.task || PDC.t('gui.agents.no_task', null, '(no task yet)');
    const tagClass = 'tag agent-' + st + (st === 'running' ? ' act' : st === 'waiting_permission' ? ' warn' : '');
    return h('div', { class: 'note-box agent-card' },
      h('div', { class: 'row' },
        h('b', { class: 'ellip', text: title }),
        h('span', { class: tagClass, text: PDC.t('gui.agents.status.' + st, null, st) }),
        a.background ? h('span', { class: 'tag', text: PDC.t('gui.agents.background', null, 'background') }) : null,
        attached ? h('span', { class: 'tag', text: PDC.t('gui.agents.attached', null, 'attached') }) : null,
        h('span', { class: 'grow' })),
      h('div', { class: 'muted small-text' },
        h('span', { class: 'mono', text: a.session_id || '' }),
        progText ? ' \u00b7 ' + progText : '',
        ' \u00b7 ' + PDC.t('gui.agents.tokens', { count: PDC.fmtInt(tokens) }, PDC.fmtInt(tokens) + ' tokens'),
        ' \u00b7 ' + costText),
      a.error ? h('div', { class: 'note-box err', text: a.error }) : null,
      files.length ? h('div', { class: 'muted small-text', style: 'margin-top:4px',
        text: PDC.t('gui.agents.changed', { count: files.length }, 'Changed files (' + files.length + ')') }) : null,
      files.length ? h('ul', { class: 'agent-files' }, files.slice(0, 20).map((f) => h('li', { text: f })),
        files.length > 20 ? h('li', { class: 'muted', text: PDC.t('gui.agents.more_files', { count: files.length - 20 }, '+' + (files.length - 20) + ' more') }) : null) : null,
      h('div', { class: 'agent-actions' },
        h('button', { class: 'small', text: 'Session controls', onclick: () => controls(a) }),
        h('button', { class: 'small', title: PDC.t('gui.agents.attach_title', null, 'attach this GUI to the session'),
          text: PDC.t('gui.agents.attach', null, 'Attach'),
          onclick: () => act(a, 'attach', {}, PDC.t('gui.agents.attach_ok', { id: a.session_id }, 'Attached to ' + a.session_id + '.')) }),
        h('button', { class: 'small', disabled: !active,
          title: PDC.t('gui.agents.steer_title', null, 'queue a note the session reads between its steps'),
          text: PDC.t('gui.agents.steer', null, 'Steer'),
          onclick: () => PDC.prompt(PDC.t('gui.agents.steer_prompt', null, 'Steer this session'), '',
            PDC.t('gui.agents.steer_ok', null, 'Send'), PDC.t('gui.agents.steer_ph', null, 'e.g. skip the migration and focus on tests'))
            .then((text) => { if (text) act(a, 'steer', { message: text }, PDC.t('gui.agents.steer_sent', null, 'Note queued for the session.')); }) }),
        h('button', { class: 'small danger', disabled: !active,
          title: PDC.picardTitle(PDC.t('gui.agents.cancel', null, 'Cancel'), PDC.t('gui.agents.cancel_title', null, "stop this session's current run")),
          text: PDC.personaLabel('cancel', PDC.t('gui.agents.cancel', null, 'Cancel')),
          onclick: () => PDC.confirm(PDC.t('gui.agents.cancel_confirm', null, "Cancel this session's run? Anything it already wrote stays on disk."), PDC.t('gui.agents.cancel', null, 'Cancel'), true)
            .then((ok) => { if (ok) act(a, 'cancel', {}, PDC.t('gui.agents.cancelled', null, 'Cancel requested.')); }) }),
        h('button', { class: 'small', title: PDC.t('gui.agents.diff_title', null, "show the session's diff (redacted)"),
          text: PDC.t('gui.agents.diff', null, 'Diff'),
          onclick: () => PDC.api('/api/agents/' + enc(a.session_id) + '/diff').then((j) => {
            if (j && j.ok) showDiff(a, j);
            else PDC.toast((j && j.detail) || PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true);
          }, () => PDC.toast(PDC.t('gui.agents.action_failed', null, 'Could not reach the daemon for that action.'), true)) })));
  };
  function paint(j) {
    if (closed) return;
    clear(list);
    if (!j || !j.ok) { status.textContent = (j && j.detail) || ''; cancelAllBtn.style.display = 'none'; return; }
    const rows = j.agents || [];
    const children = rows.filter(isChildAgent);
    const activeChildren = children.filter((c) => CHILD_ACTIVE.indexOf(String(c.status || c.state || '').toLowerCase()) >= 0);
    if (children.length) {
      cancelAllBtn.style.display = '';
      cancelAllBtn.disabled = !activeChildren.length;
    } else {
      cancelAllBtn.style.display = 'none';
    }
    status.textContent = rows.length ? PDC.t('gui.agents.count', { count: rows.length }, rows.length + ' session(s)') : '';
    if (!rows.length) {
      list.appendChild(h('div', { class: 'tip', text: PDC.t('gui.agents.empty', null, 'No live sessions. Background runs appear here while they run; start one with --background.') }));
      return;
    }
    rows.forEach((a) => list.appendChild(card(a)));
  }
  function poll(force) {
    if (closed) return;
    if (force !== true && (inFlight || (typeof document !== 'undefined' && document.hidden))) return;
    if (inFlight) return;
    inFlight = true;
    PDC.api('/api/agents').then((j) => {
      inFlight = false;
      paint(j);
    }, () => {
      inFlight = false;
      if (!closed) status.textContent = PDC.t('gui.agents.offline', null, 'The GUI server did not answer.');
    });
  }
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
  PDC.modal(PDC.t('gui.agents.title', null, 'Agents'), body, [{ label: 'Close' }], { wide: true, onClose: stop });
  poll(true);
  wt.refresh();
  timer = setInterval(poll, 3000);
}


export { _gb, _gbShort, _memText, _memCompact, HardwareBadge, serversDialog, procsDialog, AGENT_ACTIVE, CHILD_ACTIVE, childStatusLabel, inspectChildDialog, agentsDialog, PopoutAgents, SubagentCard, SUBAGENT_TERMINAL, markSubagentRetrying, retryChildAgent, cancelChildAgent, subagentParentLive, subagentStatusLabel };
