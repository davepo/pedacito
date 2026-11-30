// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Background agents, daemon sessions, servers and models drawers.

import { html, useEffect } from '../vendor.js';
import { PDC, S, clear, emit, h, stop } from '../app.js';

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
      if (!alive || document.hidden) return;
      PDC.api('/api/servers').then((j) => {
        if (!alive || !j) return;
        PDC.setMemory(j.memory);
        if (j.profile_availability) {
          S.profile_availability = j.profile_availability;
          emit();
        }
      }, () => {});
    };
    // Coming back to the tab: show the current memory immediately instead
    // of waiting out the rest of the poll interval.
    const onVisibility = () => { if (!document.hidden) loadHw(); };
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
      status.textContent = _memText(j.memory || {});
    }
    const rows = j.servers || [];
    if (!rows.length) {
      list.appendChild(h('div', { class: 'tip',
        text: 'No local servers are configured. Add a local profile in Settings \u2192 Profiles.' }));
      return;
    }
    rows.forEach((s) => {
      const loaded = s.loaded_models || [];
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


function agentsDialog() {
  const list = h('div', { class: 'agent-list' });
  const status = h('div', { class: 'muted small-text', style: 'margin-bottom:8px' });
  const body = h('div', {}, status, list);
  let timer = null;
  let closed = false;
  const stop = () => { closed = true; if (timer) clearInterval(timer); };
  const enc = (sid) => encodeURIComponent(sid);
  const act = (a, verb, payload, okText) => PDC.api('/api/agents/' + enc(a.session_id) + '/' + verb, payload)
    .then((j) => {
      if (j && j.ok) { PDC.toast(okText); poll(); }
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
  const card = (a) => {
    const st = a.state || 'idle';
    const active = AGENT_ACTIVE.indexOf(st) >= 0;
    const prog = a.progress || {};
    const progText = prog.max_steps ? (prog.step || 0) + ' / ' + prog.max_steps : (prog.phase || '');
    const tokens = (a.tokens && a.tokens.total) || 0;
    const cost = Number(a.cost_usd || 0);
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
        ' \u00b7 $' + cost.toFixed(4)),
      a.error ? h('div', { class: 'note-box err', text: a.error }) : null,
      files.length ? h('div', { class: 'muted small-text', style: 'margin-top:4px',
        text: PDC.t('gui.agents.changed', { count: files.length }, 'Changed files (' + files.length + ')') }) : null,
      files.length ? h('ul', { class: 'agent-files' }, files.slice(0, 20).map((f) => h('li', { text: f })),
        files.length > 20 ? h('li', { class: 'muted', text: PDC.t('gui.agents.more_files', { count: files.length - 20 }, '+' + (files.length - 20) + ' more') }) : null) : null,
      h('div', { class: 'agent-actions' },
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
          title: PDC.t('gui.agents.cancel_title', null, "stop this session's current run"),
          text: PDC.t('gui.agents.cancel', null, 'Cancel'),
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
    if (!j || !j.ok) { status.textContent = (j && j.detail) || ''; return; }
    const rows = j.agents || [];
    status.textContent = rows.length ? PDC.t('gui.agents.count', { count: rows.length }, rows.length + ' session(s)') : '';
    if (!rows.length) {
      list.appendChild(h('div', { class: 'tip', text: PDC.t('gui.agents.empty', null, 'No live sessions. Background runs appear here while they run; start one with --background.') }));
      return;
    }
    rows.forEach((a) => list.appendChild(card(a)));
  }
  function poll() {
    if (closed) return;
    PDC.api('/api/agents').then(paint, () => { status.textContent = PDC.t('gui.agents.offline', null, 'The GUI server did not answer.'); });
  }
  PDC.modal(PDC.t('gui.agents.title', null, 'Agents'), body, [{ label: 'Close' }], { wide: true, onClose: stop });
  poll();
  timer = setInterval(poll, 3000);
}


export { _gb, _gbShort, _memText, _memCompact, HardwareBadge, serversDialog, procsDialog, AGENT_ACTIVE, agentsDialog };
