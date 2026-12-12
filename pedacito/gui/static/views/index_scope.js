// pedacito gui view -- Index Scope & .pedacitoignore picker (WP-9013).
// Native ES module, no build, fully offline. `openIndexScopeModal()` is the
// single entry point app.js wires to. Renders the /api/index/scope folder
// tree with Include/Ignore checkboxes, per-folder file counts and estimated
// token weight, quick presets (Default Exclusions / Ignore .github & CI /
// Ignore tests / Sync with .gitignore) and one-click Apply & Reindex.
// Plain-DOM modal conventions match views/permission.js (PDC.h + PDC.modal);
// every payload reaches the page as text nodes, never innerHTML.

import { PDC } from '../app.js';

const tt = (key, vars, fallback) => PDC.t('gui.index_scope.' + key, vars || null, fallback);

let scopeModal = null;

function findNode(node, path) {
  if (!node) return null;
  if (node.path === path) return node;
  for (const child of node.children || []) {
    const hit = findNode(child, path);
    if (hit) return hit;
  }
  return null;
}

function reasonLabel(reason) {
  if (reason === 'default') return tt('reason_default', null, 'built-in default');
  if (reason === '.pedacitoignore') return '.pedacitoignore';
  if (reason === '.gitignore') return '.gitignore';
  return '';
}

function openIndexScopeModal() {
  if (scopeModal) { const m = scopeModal; scopeModal = null; m.close(); }
  const h = PDC.h;
  // decisions[path] = true (include) / false (ignore); only changed nodes.
  const st = { data: null, loading: true, error: '', decisions: {}, busy: false };
  const body = h('div', { class: 'index-scope' });

  const load = () => {
    st.loading = true; st.error = ''; render();
    PDC.api('/api/index/scope').then((j) => {
      st.loading = false;
      if (j && j.ok) { st.data = j; st.decisions = {}; }
      else st.error = (j && j.detail) || tt('error', null, 'Could not load the index scope.');
      render();
    }, () => {
      st.loading = false;
      st.error = tt('error', null, 'Could not load the index scope.');
      render();
    });
  };

  const postUpdate = (payload, okMsg) => {
    if (st.busy) return;
    st.busy = true; render();
    PDC.api('/api/index/scope', payload).then((j) => {
      st.busy = false;
      if (j && j.ok) {
        if (okMsg) PDC.toast(okMsg);
        load();
      } else {
        PDC.toast((j && j.detail) || tt('error', null, 'Could not load the index scope.'), true);
        render();
      }
    }, () => {
      st.busy = false;
      PDC.toast(tt('error', null, 'Could not load the index scope.'), true);
      render();
    });
  };

  const toggle = (node, on) => {
    if (on === !node.ignored) delete st.decisions[node.path];
    else st.decisions[node.path] = on;
    render();
  };

  const apply = () => {
    if (st.busy || !st.data) return;
    const add = [], include = [];
    Object.keys(st.decisions).forEach((path) => {
      const node = findNode(st.data.tree, path);
      if (!node) return;
      if (st.decisions[path] && node.ignored) include.push(path);
      else if (!st.decisions[path] && !node.ignored) add.push(path + '/');
    });
    st.busy = true; render();
    PDC.api('/api/index/scope', {
      add_ignores: add, include_paths: include, remove_ignores: [], reindex: true,
    }).then((j) => {
      st.busy = false;
      if (j && j.ok) {
        PDC.toast(tt('applied', null, 'Index scope saved.'));
        const rx = j.reindex || {};
        if (rx.started) PDC.toast(tt('reindex_started', null, 'Structural reindex started (no model calls).'));
        else if (rx.detail) PDC.toast(rx.detail, true);
        load();
      } else {
        PDC.toast((j && j.detail) || tt('error', null, 'Could not load the index scope.'), true);
        render();
      }
    }, () => {
      st.busy = false;
      PDC.toast(tt('error', null, 'Could not load the index scope.'), true);
      render();
    });
  };

  const preset = (name, label) => postUpdate({ preset: name, reindex: false },
    tt('preset_applied', { preset: label }, 'Preset applied: ' + label));

  const removeRule = (rule) => postUpdate({ remove_ignores: [rule], reindex: false },
    tt('rule_removed', { rule: rule }, 'Removed rule: ' + rule));

  const addPattern = (input) => {
    const value = (input.value || '').trim();
    if (!value) return;
    postUpdate({ add_ignores: [value], reindex: false },
      tt('rule_added', { rule: value }, 'Added rule: ' + value));
    input.value = '';
  };

  const treeRows = (node, depth, out) => {
    const isRoot = node.path === '';
    const decided = st.decisions[node.path];
    const included = decided !== undefined ? decided : !node.ignored;
    const row = h('div', {
      class: 'row scope-row' + (node.ignored ? ' ignored' : ''),
      style: 'align-items:center;gap:6px;padding-left:' + (depth * 16) + 'px',
    });
    if (isRoot) {
      row.appendChild(h('span', { text: '\u{1F4C1}', 'aria-hidden': 'true' }));
    } else {
      const cb = h('input', {
        type: 'checkbox', checked: included,
        title: tt('include_title', null, 'Include this folder in the index'),
        'aria-label': tt('include_aria', { path: node.path }, 'Include {path} in the index'),
      });
      cb.addEventListener('change', () => toggle(node, cb.checked));
      row.appendChild(cb);
    }
    row.appendChild(h('span', { class: 'scope-name', text: (node.name || '.') + '/' }));
    row.appendChild(h('span', {
      class: 'muted small-text',
      text: tt('counts', { included: node.included_files, files: node.files },
        node.included_files + '/' + node.files + ' files'),
    }));
    row.appendChild(h('span', { class: 'muted small-text', text: '~' + PDC.fmtTokens(node.tokens) + ' tok' }));
    const badge = reasonLabel(node.reason);
    if (node.ignored && badge) {
      row.appendChild(h('span', { class: 'badge', text: badge }));
    }
    if (node.pruned) {
      row.appendChild(h('span', {
        class: 'muted small-text',
        text: tt('hard_pruned', null, 'never walked'),
      }));
    }
    out.push(row);
    (node.children || []).forEach((child) => treeRows(child, depth + 1, out));
    if (node.truncated) {
      out.push(h('div', {
        class: 'muted small-text',
        style: 'padding-left:' + ((depth + 1) * 16) + 'px',
        text: tt('truncated', null, 'deeper folders counted, not shown'),
      }));
    }
  };

  function render() {
    PDC.clear(body);
    body.appendChild(h('p', {
      class: 'muted small-text',
      text: tt('desc', null, 'Built-in defaults always exclude VCS, CI, virtualenv, package-cache, build and .pedacito folders. Tick a folder to opt it back in (a ! negation is appended to .pedacitoignore).'),
    }));
    if (st.loading) {
      body.appendChild(h('div', { class: 'tip', text: tt('loading', null, 'Loading index scope\u2026') }));
      return;
    }
    if (st.error) {
      body.appendChild(h('div', { class: 'tip', text: st.error }));
      body.appendChild(h('button', { class: 'small', text: tt('retry', null, 'Retry'), onclick: load }));
      return;
    }
    const data = st.data || {};
    const totals = data.totals || {};

    // Quick presets.
    const presets = h('div', { class: 'row', style: 'flex-wrap:wrap;gap:6px;margin:6px 0' });
    presets.appendChild(h('span', { class: 'muted small-text', text: tt('presets_label', null, 'Presets:') }));
    [
      ['defaults', tt('preset_defaults', null, 'Default Exclusions')],
      ['ignore_ci', tt('preset_ci', null, 'Ignore .github/CI')],
      ['ignore_tests', tt('preset_tests', null, 'Ignore tests')],
      ['sync_gitignore', tt('preset_sync', null, 'Sync with .gitignore')],
    ].forEach(([name, label]) => {
      presets.appendChild(h('button', {
        class: 'small', text: label, disabled: st.busy,
        title: tt('preset_title', null, 'Apply this preset to .pedacitoignore now'),
        onclick: () => preset(name, label),
      }));
    });
    body.appendChild(presets);

    body.appendChild(h('div', {
      class: 'muted small-text',
      text: tt('totals', { included: totals.included_files || 0, files: totals.files || 0, tokens: PDC.fmtTokens(totals.tokens || 0) },
        (totals.included_files || 0) + '/' + (totals.files || 0) + ' files indexable \u00B7 ~' + PDC.fmtTokens(totals.tokens || 0) + ' tokens'),
    }));

    // Folder tree.
    const treeBox = h('div', { class: 'scope-tree', style: 'max-height:340px;overflow:auto;margin:6px 0' });
    const rows = [];
    if (data.tree) treeRows(data.tree, 0, rows);
    rows.forEach((row) => treeBox.appendChild(row));
    body.appendChild(treeBox);

    const pending = Object.keys(st.decisions).length;
    if (pending) {
      body.appendChild(h('div', {
        class: 'tip',
        text: tt('pending', { count: pending }, pending + ' pending change(s) \u2014 press Apply & Reindex to save.'),
      }));
    }

    // Current .pedacitoignore rules, each removable.
    body.appendChild(h('div', { class: 'scope-rules-head', style: 'margin-top:8px' },
      h('b', { text: tt('rules_title', null, '.pedacitoignore rules') })));
    const rules = ((data.rules || {})['.pedacitoignore'] || [])
      .map((ln) => String(ln || '').trim()).filter(Boolean);
    if (!rules.length) {
      body.appendChild(h('div', { class: 'tip', text: tt('rules_empty', null, 'No rules yet \u2014 built-in defaults apply.') }));
    } else {
      const list = h('div', { style: 'max-height:140px;overflow:auto' });
      rules.forEach((ln) => {
        const isComment = ln.startsWith('#');
        const row = h('div', { class: 'row', style: 'align-items:center;gap:6px' });
        row.appendChild(h('code', { class: isComment ? 'muted small-text' : '', text: ln }));
        if (!isComment) {
          row.appendChild(h('button', {
            class: 'ghost small', text: '\u2715', disabled: st.busy,
            title: tt('remove_title', null, 'Remove this rule'),
            'aria-label': tt('remove_aria', { rule: ln }, 'Remove rule {rule}'),
            onclick: () => removeRule(ln),
          }));
        }
        list.appendChild(row);
      });
      body.appendChild(list);
    }

    // Add a custom pattern.
    const input = h('input', {
      class: 'grow', type: 'text',
      placeholder: tt('add_ph', null, 'pattern, e.g. dist/ or !.github/workflows/'),
      'aria-label': tt('add_ph', null, 'pattern, e.g. dist/ or !.github/workflows/'),
    });
    const addBtn = h('button', {
      class: 'small', text: tt('add_btn', null, 'Add'), disabled: st.busy,
      onclick: () => addPattern(input),
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); addPattern(input); }
    });
    body.appendChild(h('div', { class: 'row', style: 'gap:6px;margin-top:6px' }, input, addBtn));
  }

  const modal = PDC.modal(tt('title', null, 'Index Scope'), body, [
    { label: tt('close', null, 'Close'), onclick: () => {} },
    {
      label: tt('apply', null, 'Apply & Reindex'), primary: true, stay: true,
      noPicard: true, noPersona: true,
      title: tt('apply_title', null, 'Save .pedacitoignore and rebuild the structural index (no model calls)'),
      onclick: () => apply(),
    },
  ], { wide: true, onClose: () => { scopeModal = null; } });
  scopeModal = modal;
  load();
  return modal;
}

export { openIndexScopeModal };
