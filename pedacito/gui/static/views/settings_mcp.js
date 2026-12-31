// pedacito gui view -- Named MCP servers editor & list (extracted from settings.js).
import { PDC } from '../app.js';

const h = (...args) => PDC.h(...args);

// Named MCP servers state: server list, curated recipes & test results.
// A server object belongs to one immutable listing. A name can be reused,
// even with different masked credentials, so never key a probe by name.
const MCP = { data: null, recipes: null, loading: false, err: '', probes: new WeakMap() };
let generation = 0;
let invalidateEditor = null;

function resetMcp(data = null) {
  generation++;
  if (invalidateEditor) invalidateEditor();
  MCP.probes = new WeakMap();
  MCP.data = data;
  MCP.loading = false;
  MCP.err = '';
}

function loadMcp(render) {
  if (MCP.loading) return;
  resetMcp();
  const request = generation;
  MCP.loading = true;
  Promise.all([
    PDC.api('/api/mcp/servers'),
    MCP.recipes ? Promise.resolve({ ok: true, recipes: MCP.recipes }) : PDC.api('/api/mcp/recipes'),
  ]).then((pair) => {
    if (request !== generation) return;
    const j = pair[0], rj = pair[1];
    MCP.loading = false;
    if (j && j.ok) MCP.data = j;
    else MCP.err = (j && j.detail) || 'could not read the MCP servers';
    if (rj && rj.ok && Array.isArray(rj.recipes)) MCP.recipes = rj.recipes;
    render();
  }, () => {
    if (request !== generation) return;
    MCP.loading = false; MCP.err = 'The GUI server did not answer.'; render();
  });
}

function testMcp(s, mcpPayload, render) {
  const probe = { testing: true };
  MCP.probes.set(s, probe);
  render();
  function finish(result) {
    if (MCP.probes.get(s) !== probe) return;
    MCP.probes.set(s, { result });
    render();
  }
  return PDC.api('/api/mcp/servers/test', mcpPayload(s)).then(
    (j) => finish(j.ok ? j : { error: j.detail || 'test failed', tools: [] }),
    () => finish({ error: 'The GUI server did not answer.', tools: [] }));
}

function deleteMcp(s, render) {
  PDC.confirm('Delete MCP server "' + s.name + '" from the ' + (s.source === 'project' ? 'project' : 'user') + ' config?\n\nThe list of tools it exposes disappears with it; a .bak copy of the file is kept.', 'Delete it', true).then((ok) => {
    if (!ok) return;
    PDC.api('/api/mcp/servers/delete', { name: s.name, file: s.source || 'user' }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not delete it', true); return; }
      resetMcp(j); PDC.toast('MCP server "' + s.name + '" deleted.');
      PDC.refreshState(); render();
    });
  });
}

function openMcpEditor(existing, saveMcp) {
  const isNew = !existing;
  const s = existing || {
    name: '', transport: 'stdio', command: '',
    args: [], url: '', env: {}, trusted: false, enabled: true,
  };
  const name = h('input', { type: 'text', value: s.name, disabled: !isNew, placeholder: 'e.g. docs', spellcheck: false });
  const transport = h('select', {}, [
    h('option', { value: 'stdio', text: 'stdio \u2014 command + args' }),
    h('option', { value: 'http', text: 'http \u2014 Streamable HTTP url' }),
    h('option', { value: 'sse', text: 'sse \u2014 legacy Server-Sent Events url (WP-91003)' }),
  ]);
  transport.value = s.transport || 'stdio';
  const command = h('input', { type: 'text', value: s.command || '', class: 'grow', spellcheck: false, placeholder: 'e.g. python or npx' });
  const args = h('textarea', { spellcheck: false, placeholder: 'one argument per line, e.g.\n/path/to/server.py\n--stdio' });
  args.value = (s.args || []).join('\n');
  const url = h('input', { type: 'text', value: s.url || '', class: 'grow', spellcheck: false, placeholder: 'http://127.0.0.1:PORT/mcp (or /sse endpoint)' });
  const env = h('textarea', { spellcheck: false, placeholder: 'one per line:\nDOCS_TOKEN=...' });
  env.value = Object.keys(s.env || {}).map((k) => k + '=' + s.env[k]).join('\n');
  const trusted = h('input', { type: 'checkbox', checked: !!s.trusted });
  const enabled = h('input', { type: 'checkbox', checked: s.enabled !== false });
  const stdioBox = h('div', { class: 'form' },
    h('label', { text: 'Command' }), command,
    h('label', { text: 'Arguments (one per line)' }), args);
  const httpBox = h('div', { class: 'form' }, h('label', { text: 'URL' }), url);
  function paintTransport() {
    stdioBox.style.display = transport.value === 'stdio' ? '' : 'none';
    // Legacy SSE shares the URL box: transport 'sse' carries a url like http.
    httpBox.style.display = (transport.value === 'http' || transport.value === 'sse') ? '' : 'none';
  }
  transport.addEventListener('change', paintTransport);
  paintTransport();
  const out = h('div', { class: 'note-box', style: 'margin-top:8px' });
  function parseEnv() {
    const obj = {};
    env.value.split(/\r?\n/).forEach((raw) => {
      const line = raw.trim();
      if (!line || line.charAt(0) === '#') return;
      const at = line.indexOf('=');
      if (at < 0) { obj[line] = ''; return; }
      obj[line.slice(0, at).trim()] = line.slice(at + 1).trim();
    });
    return obj;
  }
  function payload() {
    const useUrl = transport.value === 'http' || transport.value === 'sse';
    return {
      name: name.value.trim(), transport: transport.value,
      command: transport.value === 'stdio' ? command.value.trim() : '',
      args: transport.value === 'stdio' ? args.value.split(/\r?\n/).map((a) => a.trim()).filter((a) => a) : [],
      url: useUrl ? url.value.trim() : '', env: parseEnv(),
      trusted: trusted.checked, enabled: enabled.checked,
      file: s.source || 'user',
    };
  }
  let modal = null;
  let probeId = 0;
  function invalidate() {
    probeId++;
    out.className = 'note-box';
    PDC.clear(out);
  }
  const footer = [
    { label: 'Cancel' },
    {
      label: 'Test',
      onclick: () => {
        const id = ++probeId, snapshot = generation;
        const current = () => id === probeId && snapshot === generation && out.isConnected;
        out.className = 'note-box';
        out.textContent = 'Starting the server and listing tools (5s budget)\u2026';
        PDC.api('/api/mcp/servers/test', payload()).then((j) => {
          if (!current()) return;
          if (!j.ok) { out.className = 'note-box err'; out.textContent = j.detail || 'test failed'; return; }
          out.className = 'note-box';
          PDC.clear(out);
          out.appendChild(h('b', {
            text: j.tools && j.tools.length
              ? '\u2713 ' + j.tools.length + ' tool(s) from ' + j.name
              : '\u2717 no tools listed',
          }));
          (j.tools || []).forEach((item) => {
            out.appendChild(h('div', { class: 'small-text' }, h('code', { text: item.name }), ' \u2014 ' + (item.description || '')));
          });
          if (j.error) out.appendChild(h('div', { class: 'muted small-text', text: j.error }));
        }, () => {
          if (!current()) return;
          out.className = 'note-box err';
          out.textContent = 'The GUI server did not answer.';
        });
        return false;
      },
    },
    {
      label: isNew ? 'Add server' : 'Save changes',
      primary: true,
      onclick: () => {
        const body = payload();
        if (!body.name) { PDC.toast('Give the server a name.', true); return false; }
        saveMcp(body, 'MCP server "' + body.name + '" saved.').then((j) => {
          if (j.ok && modal) modal.close();
        });
        return false;
      },
    },
  ];
  const body = h('div', {},
    h('div', { class: 'form' },
      h('label', { text: 'Name' }), name,
      h('label', { text: 'Transport' }), transport),
    stdioBox, httpBox,
    h('div', { class: 'form' },
      h('label', { text: 'Environment (KEY=VALUE per line)' }), env,
      h('label', { class: 'chk' }, enabled, ' Enabled (disabled servers are not offered to the model)'),
      h('label', { class: 'chk' }, trusted, ' Trusted (when off, every tool call asks the permission broker first)')),
    h('div', {
      class: 'note-box small-text', style: 'margin-top:8px',
      text: 'Security: an MCP server is another program with its own privileges. trusted = false is the safe default \u2014 pedacito parks each tool call in the permission dialog until you allow it. The user config is written for new servers; a project .pedacito.toml is only accepted after you trust it.',
    }),
    out);
  body.addEventListener('input', invalidate);
  body.addEventListener('change', invalidate);
  invalidateEditor = invalidate;
  modal = PDC.modal(isNew ? 'Add MCP Server' : 'Edit MCP Server \u2014 ' + s.name, body, footer, {
    wide: true, onClose: () => { if (invalidateEditor === invalidate) invalidateEditor = null; },
  });
  setTimeout(() => { if (isNew) name.focus(); }, 30);
}

// ---------------------------------------------------------------------------
// WP-91003: auto-detected "Editors & local MCP" (Settings -> Integrations /
// MCP only; nothing renders on the default screen — Invariant 7). Fed by
// GET /api/integrations; every action below is an explicit one-click opt-in
// (POST /api/integrations/enable). No background downloads, no permission
// broadening, and the offline Python core is untouched.
// Contract (Slice 9A): {ok, editors:[{id,name,installed,path,...}],
// mcp_servers:[...], runtime:{node:{status,version,guidance_en,guidance_es},
// typescript:{...}}, core:{offline_python:true,...}}. Field access is
// defensive so a not-yet-landed backend degrades to a clear message.
const INTEG = { data: null, loading: false, err: '', busy: {} };
let integGeneration = 0;

// PDC.t with an inline ES fallback: locale catalogs gain the key later
// (Slice 9C), but the ES text is already correct today.
function tt(key, es, en, vars) {
  return PDC.t(key, vars, PDC.lang === 'es' ? es : en);
}

function integGuidance(rt) {
  const es = String((rt && (rt.guidance_es || rt.guidance_es_text)) || '');
  const en = String((rt && (rt.guidance_en || rt.guidance_en_text || rt.guidance)) || '');
  return PDC.lang === 'es' ? (es || en) : en;
}

function runtimeStatusLabel(status) {
  const s = String(status || 'unknown');
  if (s === 'present') return tt('settings.integrations.rt_present', 'present', 'present');
  if (s === 'missing') return tt('settings.integrations.rt_missing', 'no detectado', 'missing');
  if (s === 'incompatible') return tt('settings.integrations.rt_incompatible', 'incompatible', 'incompatible');
  return tt('settings.integrations.rt_unknown', 'estado desconocido', 'unknown');
}

function runtimeRow(name, rt, render) {
  const status = String((rt && rt.status) || 'unknown');
  const version = rt && rt.version ? String(rt.version) : '';
  const row = h('div', { class: 'row', style: 'margin:4px 0;flex-wrap:wrap;gap:6px' },
    h('span', { class: 'mono small-text', text: name }),
    h('span', { class: 'tag', text: runtimeStatusLabel(status) }),
    version ? h('span', { class: 'muted small-text', text: version }) : null);
  const guidance = integGuidance(rt);
  if (guidance && status !== 'present') {
    row.appendChild(h('div', { class: 'muted small-text', style: 'width:100%',
      text: guidance }));
  }
  if (status !== 'present') {
    row.appendChild(h('button', {
      class: 'small',
      text: INTEG.busy['runtime:' + name]
        ? tt('settings.integrations.enabling', 'Activando\u2026', 'Enabling\u2026')
        : tt('settings.integrations.rt_enable', 'Activar', 'Enable'),
      disabled: !!INTEG.busy['runtime:' + name],
      onclick: () => enableIntegration('runtime', name, render),
    }));
  }
  return row;
}

function loadIntegrations(render) {
  if (INTEG.loading) return;
  integGeneration++;
  const request = integGeneration;
  INTEG.loading = true;
  INTEG.err = '';
  PDC.api('/api/integrations').then((j) => {
    if (request !== integGeneration) return;
    INTEG.loading = false;
    if (j && (j.ok || j.editors || j.mcp_servers || j.runtime)) INTEG.data = j;
    else INTEG.err = (j && (j.detail || j.error)) ||
      tt('settings.integrations.unavailable',
        'La detección de editores aún no está disponible.',
        'Editor detection is not available yet.');
    render();
  }, () => {
    if (request !== integGeneration) return;
    INTEG.loading = false;
    INTEG.err = tt('settings.integrations.unreachable',
      'El servidor de la GUI no respondió.', 'The GUI server did not answer.');
    render();
  });
}

function enableIntegration(kind, id, render) {
  const busyKey = kind + ':' + id;
  if (INTEG.busy[busyKey]) return;
  INTEG.busy[busyKey] = true;
  render();
  PDC.api('/api/integrations/enable', { kind: kind, id: id }).then((j) => {
    delete INTEG.busy[busyKey];
    if (j && j.ok) {
      PDC.toast(tt('settings.integrations.enabled_toast',
        'Activado: {id}.', 'Enabled: {id}.', { id: id }));
      loadIntegrations(render);
    } else {
      PDC.toast((j && (j.detail || j.error)) ||
        tt('settings.integrations.enable_failed',
          'No se pudo activar {id}.', 'Could not enable {id}.', { id: id }), true);
      render();
    }
  }, () => {
    delete INTEG.busy[busyKey];
    PDC.toast(tt('settings.integrations.unreachable',
      'El servidor de la GUI no respondió.', 'The GUI server did not answer.'), true);
    render();
  });
}

function asEntry(item) {
  if (typeof item === 'string') return { id: item, name: item };
  if (item && typeof item === 'object') return item;
  return null;
}

function renderIntegrations(box, render) {
  if (!INTEG.data && !INTEG.loading && !INTEG.err) loadIntegrations(render);
  const section = h('div', { class: 'note-box', style: 'margin-bottom:10px' });
  section.appendChild(h('div', { class: 'row' },
    h('b', { text: tt('settings.integrations.title',
      'Editores y MCP locales detectados', 'Detected editors & local MCP') }),
    h('span', { class: 'grow' }),
    h('button', {
      class: 'small',
      text: INTEG.loading
        ? tt('settings.integrations.scanning', 'Detectando\u2026', 'Detecting\u2026')
        : tt('settings.integrations.refresh', 'Re-detectar', 'Re-detect'),
      disabled: INTEG.loading,
      onclick: () => { loadIntegrations(render); },
    })));
  section.appendChild(h('div', { class: 'small-text muted',
    text: tt('settings.integrations.opt_in_note',
      'Nada se activa solo: cada botón es una activación explícita (opt-in). No hay descargas en segundo plano ni permisos más amplios, y el núcleo offline de Python sigue intacto.',
      'Nothing enables itself: every button is an explicit opt-in. No background downloads, no broader permissions, and the offline Python core stays untouched.') }));
  if (INTEG.err) {
    section.appendChild(h('div', { class: 'small-text err', style: 'margin-top:4px', text: INTEG.err }));
    box.appendChild(section);
    return;
  }
  if (INTEG.loading && !INTEG.data) {
    section.appendChild(h('div', { class: 'tip',
      text: tt('settings.integrations.scanning', 'Detectando\u2026', 'Detecting\u2026') }));
    box.appendChild(section);
    return;
  }
  const data = INTEG.data || {};
  // --- editors -------------------------------------------------------------
  const editors = (Array.isArray(data.editors) ? data.editors : [])
    .map(asEntry).filter(Boolean);
  section.appendChild(h('div', { class: 'small-text', style: 'margin-top:6px',
    text: tt('settings.integrations.editors_title', 'Editores', 'Editors') }));
  if (!editors.length) {
    section.appendChild(h('div', { class: 'muted small-text',
      text: tt('settings.integrations.no_editors',
        'No se detectó VS Code ni Zed en este equipo. Instálalo luego y pulsa "Re-detectar".',
        'No VS Code or Zed installation was detected on this machine. Install one and press "Re-detect".') }));
  } else {
    editors.forEach((e) => {
      const id = String(e.id || e.name || '');
      const installed = e.installed !== false && e.installed !== 'no';
      section.appendChild(h('div', { class: 'row', style: 'margin:4px 0;flex-wrap:wrap;gap:6px' },
        h('span', { class: 'mono small-text', text: String(e.name || id) }),
        h('span', { class: 'tag' + (installed ? ' act' : ''),
          text: installed
            ? tt('settings.integrations.detected', 'instalado', 'installed')
            : tt('settings.integrations.not_detected', 'no detectado', 'not detected') }),
        e.path ? h('span', { class: 'mono muted small-text', text: String(e.path) }) : null,
        h('span', { class: 'grow' }),
        h('button', {
          class: 'small',
          text: INTEG.busy['editor:' + id]
            ? tt('settings.integrations.enabling', 'Activando\u2026', 'Enabling\u2026')
            : tt('settings.integrations.editor_enable', 'Activar integración', 'Enable integration'),
          disabled: !!INTEG.busy['editor:' + id] || !installed,
          onclick: () => enableIntegration('editor', id, render),
        })));
    });
  }
  // --- local MCP servers ----------------------------------------------------
  const servers = (Array.isArray(data.mcp_servers) ? data.mcp_servers : [])
    .map(asEntry).filter(Boolean);
  section.appendChild(h('div', { class: 'small-text', style: 'margin-top:8px',
    text: tt('settings.integrations.mcp_title', 'Servidores MCP locales', 'Local MCP servers') }));
  if (!servers.length) {
    section.appendChild(h('div', { class: 'muted small-text',
      text: tt('settings.integrations.no_mcp',
        'No se detectaron servidores MCP locales. Los que agregues abajo siguen siendo tuyos.',
        'No local MCP servers were detected. Any you add below remain fully under your control.') }));
  } else {
    servers.forEach((m) => {
      const id = String(m.id || m.name || '');
      section.appendChild(h('div', { class: 'row', style: 'margin:4px 0;flex-wrap:wrap;gap:6px' },
        h('span', { class: 'mono small-text', text: String(m.name || id) }),
        m.command ? h('span', { class: 'mono muted small-text', text: String(m.command) }) : null,
        h('span', { class: 'grow' }),
        h('button', {
          class: 'small',
          text: INTEG.busy['mcp:' + id]
            ? tt('settings.integrations.connecting', 'Conectando\u2026', 'Connecting\u2026')
            : tt('settings.integrations.mcp_connect', 'Conectar', 'Connect'),
          disabled: !!INTEG.busy['mcp:' + id],
          onclick: () => enableIntegration('mcp', id, render),
        })));
    });
  }
  // --- optional Node/TypeScript runtime --------------------------------------
  const runtime = data.runtime || {};
  section.appendChild(h('div', { class: 'small-text', style: 'margin-top:8px',
    text: tt('settings.integrations.runtime_title',
      'Runtime opcional (Node/TypeScript)', 'Optional runtime (Node/TypeScript)') }));
  section.appendChild(runtimeRow('node', runtime.node, render));
  section.appendChild(runtimeRow('typescript', runtime.typescript, render));
  const core = data.core || {};
  if (core.offline_python !== false) {
    section.appendChild(h('div', { class: 'small-text', style: 'margin-top:6px',
      text: tt('settings.integrations.core_note',
        'Sin Node/TypeScript Pedacito sigue funcionando al 100% como programación offline en Python; este runtime solo habilita integraciones de editor opcionales.',
        'Without Node/TypeScript, Pedacito still works 100% as offline Python coding; the runtime only unlocks optional editor integrations.') }));
  }
  box.appendChild(section);
}

function renderMcpServers(box, ctx) {
  renderIntegrations(box, ctx.render);
  const servers = MCP.data.servers || [];
  if (!servers.length) {
    box.appendChild(h('div', { class: 'tip', text: 'No named MCP servers yet. Add one above; a stdio server needs a command and args, an http/sse server needs its url.' }));
    return;
  }
  servers.forEach((s) => {
    const tools = s.tools || [];
    const { testing, result: test } = MCP.probes.get(s) || {};
    const card = h('div', { class: 'note-box', style: 'margin-bottom:10px' });
    card.appendChild(h('div', { class: 'row' },
      h('b', { text: s.name }),
      h('span', { class: 'tag', text: s.transport }),
      h('span', { class: 'tag' + (s.trusted ? ' act' : ''), text: s.trusted ? 'trusted' : 'asks permission' }),
      h('span', { class: 'tag', text: s.source === 'project' ? 'project config' : 'user config' }),
      h('span', { class: 'grow' }),
      h('button', { class: 'small', text: 'Edit', onclick: () => openMcpEditor(s, ctx.saveMcp) }),
      h('button', { class: 'small', text: testing ? 'Testing\u2026' : 'Test', disabled: !!testing, onclick: () => testMcp(s, ctx.mcpPayload, ctx.render) }),
      h('button', { class: 'small danger', text: 'Delete', onclick: () => deleteMcp(s, ctx.render) })));
    card.appendChild(h('div', {
      class: 'mono small-text', style: 'margin-top:4px',
      text: (s.transport === 'http' || s.transport === 'sse') ? ('url: ' + s.url)
        : ('command: ' + s.command + (s.args && s.args.length ? ' ' + s.args.join(' ') : '')),
    }));
    if (s.env && Object.keys(s.env).length) {
      card.appendChild(h('div', { class: 'muted small-text', text: 'env: ' + Object.keys(s.env).join(', ') }));
    }
    card.appendChild(h('div', { class: 'row', style: 'margin-top:6px' },
      h('label', { class: 'chk' }, h('input', {
        type: 'checkbox', checked: !!s.enabled,
        onchange: (e) => { ctx.saveMcp(ctx.mcpPayload(s, { enabled: e.target.checked }), 'MCP server ' + s.name + ' ' + (e.target.checked ? 'enabled' : 'disabled') + '.'); },
      }), 'enabled'),
      h('label', { class: 'chk' }, h('input', {
        type: 'checkbox', checked: !!s.trusted,
        onchange: (e) => { ctx.saveMcp(ctx.mcpPayload(s, { trusted: e.target.checked }), 'MCP server ' + s.name + ' ' + (e.target.checked ? 'trusted' : 'now asks permission for every call') + '.'); },
      }), 'trusted \u2014 untrusted servers prompt for permission on every tool call')));
    card.appendChild(h('div', {
      class: 'small-text', style: 'margin-top:6px',
      text: tools.length ? ('Tools: ' + tools.map((item) => item.name).join(', '))
        : 'No tools listed (the server may be down, slow, or expose none).',
    }));
    if (test) {
      card.appendChild(h('div', {
        class: 'small-text' + (test.error ? ' err' : ''), style: 'margin-top:4px',
        text: (test.tools && test.tools.length
          ? '\u2713 ' + test.tools.length + ' tool(s): ' + test.tools.map((item) => item.name).join(', ')
          : '\u2717 ' + (test.error || 'no tools')),
      }));
    }
    box.appendChild(card);
  });
}

export { MCP, deleteMcp, loadMcp, openMcpEditor, renderMcpServers, resetMcp, testMcp };
