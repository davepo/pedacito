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
  ]);
  transport.value = s.transport || 'stdio';
  const command = h('input', { type: 'text', value: s.command || '', class: 'grow', spellcheck: false, placeholder: 'e.g. python or npx' });
  const args = h('textarea', { spellcheck: false, placeholder: 'one argument per line, e.g.\n/path/to/server.py\n--stdio' });
  args.value = (s.args || []).join('\n');
  const url = h('input', { type: 'text', value: s.url || '', class: 'grow', spellcheck: false, placeholder: 'http://127.0.0.1:PORT/mcp' });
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
    httpBox.style.display = transport.value === 'http' ? '' : 'none';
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
    return {
      name: name.value.trim(), transport: transport.value,
      command: transport.value === 'stdio' ? command.value.trim() : '',
      args: transport.value === 'stdio' ? args.value.split(/\r?\n/).map((a) => a.trim()).filter((a) => a) : [],
      url: transport.value === 'http' ? url.value.trim() : '', env: parseEnv(),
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

function renderMcpServers(box, ctx) {
  const servers = MCP.data.servers || [];
  if (!servers.length) {
    box.appendChild(h('div', { class: 'tip', text: 'No named MCP servers yet. Add one above; a stdio server needs a command and args, an HTTP server needs its url.' }));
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
      text: s.transport === 'http' ? ('url: ' + s.url)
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
