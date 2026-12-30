// WP-91002 Part A: Extensions manager (Settings -> Extensions, advanced tab).
// Extensions stay invisible on the default fresh-install coding screen
// (Invariant 7): this view only ever renders inside the advanced Settings
// surface, behind the single Show Advanced Settings toggle. Everything runs
// through the local /api/extensions endpoints (offline, no frontend build).
import { PDC } from '../app.js';

var h = function () { return PDC.h.apply(PDC, arguments); };
var t = function (key, vars, fb) {
  return (PDC.t ? PDC.t(key, vars, fb) : (fb !== undefined ? fb : key));
};

// Manager state: one listing at a time (a name can be reinstalled/rolled
// back, so never key a row by name alone).
var EXT = { data: null, loading: false, err: '', busy: '' };
var TEST = { path: '', busy: false, out: '', ok: null };
var generation = 0;

function resetExtensions(data) {
  generation++;
  EXT.data = data || null;
  EXT.loading = false;
  EXT.err = '';
  EXT.busy = '';
}

function loadExtensions(render) {
  if (EXT.loading) return;
  generation++;
  var request = generation;
  EXT.loading = true;
  PDC.api('/api/extensions').then(function (j) {
    if (request !== generation) return;
    EXT.loading = false;
    if (j && j.ok) { EXT.data = j; EXT.err = ''; }
    else EXT.err = (j && j.detail) || t('settings.extensions.unavailable', null,
      'The extensions manager is unavailable in this install.');
    if (render) render();
  }, function () {
    if (request !== generation) return;
    EXT.loading = false;
    EXT.err = t('settings.extensions.server_no_answer', null,
      'The GUI server did not answer.');
    if (render) render();
  });
}

function act(action, payload, name, render) {
  if (EXT.busy) return;
  EXT.busy = name || action;
  PDC.api('/api/extensions/' + action, payload).then(function (j) {
    EXT.busy = '';
    if (j && j.extensions) EXT.data = j;
    if (j && j.ok) PDC.toast(t('settings.extensions.done', null, 'Done.'));
    else PDC.toast((j && j.detail) || t('settings.extensions.failed', null,
      'The action failed.'), true);
    PDC.refreshState();
    if (render) render();
  }, function () {
    EXT.busy = '';
    PDC.toast(t('settings.extensions.server_no_answer', null,
      'The GUI server did not answer.'), true);
    if (render) render();
  });
}

function runTest(render) {
  if (TEST.busy || !TEST.path) return;
  TEST.busy = true;
  TEST.out = '';
  TEST.ok = null;
  PDC.api('/api/extensions/test', { path: TEST.path }).then(function (j) {
    TEST.busy = false;
    TEST.ok = !!(j && j.ok);
    TEST.out = (j && (j.detail || (j.ok ? 'ok' : 'failed'))) ||
      t('settings.extensions.server_no_answer', null,
        'The GUI server did not answer.');
    if (render) render();
  }, function () {
    TEST.busy = false;
    TEST.ok = false;
    TEST.out = t('settings.extensions.server_no_answer', null,
      'The GUI server did not answer.');
    if (render) render();
  });
}

function rowActions(row, render) {
  var enabled = row.enabled !== false && row.status !== 'disabled'
    && row.status !== 'crashed';
  var kids = [];
  kids.push(h('button', {
    class: 'small', text: enabled
      ? t('settings.extensions.disable', null, 'Disable')
      : t('settings.extensions.enable', null, 'Enable'),
    disabled: EXT.busy === row.name ? true : null,
    onclick: function () {
      act(enabled ? 'disable' : 'enable', { name: row.name }, row.name, render);
    },
  }));
  kids.push(h('button', {
    class: 'small', text: t('settings.extensions.rollback', null, 'Roll back'),
    disabled: EXT.busy === row.name ? true : null,
    title: t('settings.extensions.rollback_title', null,
      'Restore the previously installed version'),
    onclick: function () { act('rollback', { name: row.name }, row.name, render); },
  }));
  kids.push(h('button', {
    class: 'small', text: t('settings.extensions.remove', null, 'Remove'),
    disabled: EXT.busy === row.name ? true : null,
    onclick: function () {
      PDC.confirm(t('settings.extensions.remove_confirm', { name: row.name },
        'Remove extension "' + row.name + '"? Its registrations are unwound deterministically before the files are deleted.'), t('settings.extensions.remove', null, 'Remove'), true)
        .then(function (ok) {
          if (ok) act('remove', { name: row.name }, row.name, render);
        });
    },
  }));
  return kids;
}

function renderRows(box, render) {
  var rows = (EXT.data && EXT.data.extensions) || [];
  if (!rows.length) {
    box.appendChild(h('div', { class: 'note-box muted',
      text: t('settings.extensions.none_installed', null,
        'No extensions installed yet. Install one from a local path to try it.') }));
    return;
  }
  rows.forEach(function (row) {
    if (!row || typeof row !== 'object') return;
    var enabled = row.enabled !== false && row.status !== 'disabled'
      && row.status !== 'crashed';
    var stateText = row.status === 'crashed' ? 'crashed'
      : (enabled ? t('settings.extensions.status_enabled', null, 'enabled')
                 : t('settings.extensions.status_disabled', null, 'disabled'));
    box.appendChild(h('div', { class: 'row', style: 'gap:8px;flex-wrap:wrap;border-top:1px solid var(--border,#333);padding:8px 0' },
      h('b', { text: row.name || '?' }),
      h('span', { class: 'mono muted small-text', text: row.version ? ('v' + row.version) : '' }),
      h('span', { class: 'small-text ' + (enabled ? '' : 'muted'), text: stateText }),
      h('span', { class: 'muted small-text grow', text: row.description || row.source || '' }),
      h('span', { class: 'grow' }),
      rowActions(row, render)));
  });
}

function extensionsTab(render) {
  if (!EXT.data && !EXT.loading && !EXT.err) loadExtensions(render);
  var box = h('div', {});
  box.appendChild(h('div', { class: 'note-box' },
    h('b', { text: t('settings.extensions.title', null, 'Extensions & tools') }),
    h('div', { class: 'small-text',
      text: t('settings.extensions.hint', null,
        'Offline extensions ship a versioned capability manifest. Nothing runs at startup until an extension is installed and enabled, and every managed tool, hook and listener is unwound when you disable, roll back or remove it.') })));
  if (EXT.err) box.appendChild(h('div', { class: 'note-box err', text: EXT.err }));
  if (EXT.loading || !EXT.data) {
    box.appendChild(EXT.err
      ? h('button', { text: t('settings.extensions.retry', null, 'Retry'),
          onclick: function () { resetExtensions(); loadExtensions(render); render(); } })
      : h('div', { class: 'tip', text: t('settings.extensions.loading', null, 'Loading extensions\u2026') }));
    return box;
  }
  // Install row.
  var source = h('input', { type: 'text', class: 'grow', spellcheck: false,
    placeholder: t('settings.extensions.install_placeholder', null,
      'path or name, e.g. /path/to/my-extension'),
    title: t('settings.extensions.install_title', null,
      'A local directory with a pedacito-package.toml, or a known bundled name') });
  var trust = h('input', { type: 'checkbox' });
  box.appendChild(h('div', { class: 'row', style: 'margin:10px 0;flex-wrap:wrap;gap:6px' },
    source,
    h('label', { class: 'chk', title: t('settings.extensions.trust_title', null,
        'Trust the source without an extra review prompt') },
      trust, ' ', t('settings.extensions.trust', null, 'Trust source')),
    h('button', { class: 'primary small', text: t('settings.extensions.install', null, 'Install'),
      onclick: function () {
        var v = (source.value || '').trim();
        if (!v) { PDC.toast(t('settings.extensions.install_need_source', null,
          'Enter a path or name first.'), true); return; }
        act('install', { source: v, trust: trust.checked }, '', render);
      } }),
    h('span', { class: 'muted small-text grow',
      text: (((EXT.data.extensions || []).length) + ' ' +
        t('settings.extensions.count', null, 'installed')) })));
  renderRows(box, render);
  // Offline test harness.
  var testPath = h('input', { type: 'text', class: 'grow', spellcheck: false,
    value: TEST.path || '',
    placeholder: t('settings.extensions.test_placeholder', null,
      'path to test, e.g. /path/to/my-extension'),
    oninput: function () { TEST.path = testPath.value; } });
  box.appendChild(h('div', { class: 'row', style: 'margin:10px 0;flex-wrap:wrap;gap:6px' },
    testPath,
    h('button', { class: 'small', text: t('settings.extensions.test', null, 'Test'),
      disabled: TEST.busy ? true : null,
      title: t('settings.extensions.test_title', null,
        'Run the offline extension test harness (no network, no side effects)'),
      onclick: function () { runTest(render); } }),
    h('span', { class: 'mono small-text grow', style: TEST.ok === false ? 'color:var(--err,#f66)' : '',
      text: TEST.out || '' })));
  return box;
}

export { EXT, TEST, resetExtensions, loadExtensions, extensionsTab };
