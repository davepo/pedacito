// pedacito gui view -- Unified theme token engine & Theme Manager modal (extracted from app.js).
import { $, PDC, clear, h } from '../app.js';

const THEME_FIELDS = [
  ['bg', 'Background'], ['surface', 'Surface'],
  ['surface_alt', 'Surface alt'], ['text', 'Text'], ['muted', 'Muted text'],
  ['accent', 'Accent'], ['border', 'Border'], ['success', 'Success'],
  ['warning', 'Warning'], ['danger', 'Danger'],
];
const THEME_TOKEN_KEYS = THEME_FIELDS.map((f) => f[0]);

function themeContrast(hex) {
  const raw = String(hex || '').replace('#', '');
  if (raw.length !== 6) return '#ffffff';
  const r = parseInt(raw.slice(0, 2), 16);
  const g = parseInt(raw.slice(2, 4), 16);
  const b = parseInt(raw.slice(4, 6), 16);
  return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.55
    ? '#111111' : '#ffffff';
}

function themeCssProperties(t) {
  const mix = (a, b, pct) => 'color-mix(in srgb, ' + a + ' ' + pct + '%, ' + b + ')';
  return {
    '--bg': t.bg, '--surface': t.surface, '--surface-alt': t.surface_alt,
    '--text': t.text, '--muted': t.muted, '--accent': t.accent,
    '--border': t.border, '--success': t.success, '--warning': t.warning,
    '--danger': t.danger,
    '--panel': t.surface, '--panel2': t.surface_alt, '--panel3': t.surface_alt,
    '--line': t.border, '--line2': t.border, '--soft': t.surface_alt,
    '--ok': t.success, '--err': t.danger, '--warn': t.warning,
    '--accent-soft': mix(t.accent, t.surface, 22),
    '--accent-fg': themeContrast(t.accent),
    '--danger-fg': themeContrast(t.danger),
    '--add-bg': t.success, '--del-bg': t.danger,
    '--term-bg': t.bg, '--term-text': t.text, '--code-bg': t.surface,
    '--ansi-0': t.muted, '--ansi-1': t.danger, '--ansi-2': t.success,
    '--ansi-3': t.warning, '--ansi-4': t.accent, '--ansi-5': t.accent,
    '--ansi-6': t.accent, '--ansi-7': t.text,
  };
}

function applyThemeTokens(tokens, name) {
  if (!tokens) return;
  const css = themeCssProperties(tokens);
  const root = document.documentElement;
  Object.keys(css).forEach((key) => {
    if (css[key]) root.style.setProperty(key, css[key]);
  });
  const scheme = themeContrast(tokens.bg) === '#111111' ? 'light' : 'dark';
  root.style.colorScheme = scheme;
  root.dataset.scheme = scheme;
  document.documentElement.dataset.themeName = name || '';
  const btn = $('themeBtn');
  if (btn && name) btn.title = 'theme: ' + name + ' \u2014 open the Theme Manager';
  try {
    localStorage.setItem('pedacito_theme_tokens', JSON.stringify(tokens));
    localStorage.setItem('pedacito_theme_css', JSON.stringify(css));
    localStorage.setItem('pedacito_theme_name', name || '');
  } catch (err) {}
}

function clearThemeTokens() {
  const root = document.documentElement;
  Object.keys(themeCssProperties({
    bg: '#000000', surface: '#000000', surface_alt: '#000000',
    text: '#000000', muted: '#000000', accent: '#000000',
    border: '#000000', success: '#000000', warning: '#000000',
    danger: '#000000',
  })).forEach((key) => root.style.removeProperty(key));
  root.style.colorScheme = '';
  root.removeAttribute('data-scheme');
  try {
    localStorage.removeItem('pedacito_theme_tokens');
    localStorage.removeItem('pedacito_theme_css');
    localStorage.removeItem('pedacito_theme_name');
  } catch (err) {}
}

function expandThemeHex(value) {
  let text = String(value || '').trim();
  if (!text.startsWith('#')) text = '#' + text;
  if (/^#[0-9a-f]{3}$/i.test(text)) {
    text = '#' + text.slice(1).split('').map((c) => c + c).join('');
  }
  return /^#[0-9a-f]{6}$/i.test(text) ? text.toLowerCase() : null;
}

function openThemeManagerModal(showThemeManager) {
  PDC.api('/api/themes').then((j) => {
    if (!j || !j.ok) {
      PDC.toast('Could not load themes: ' + ((j && j.detail) || 'server error'), true);
      return;
    }
    showThemeManager(j);
  }).catch(() => PDC.toast('Could not load themes (server unreachable).', true));
}

function buildThemeManagerUI(initial, st, callbacks) {
  const grid = h('div', { class: 'theme-grid', id: 'themeGrid' });
  const editor = h('div', { class: 'theme-editor' });
  const status = h('div', { class: 'theme-status', id: 'themeStatus' });
  const nameInp = h('input', {
    type: 'text', class: 'theme-name',
    id: 'themeName', placeholder: 'custom theme name', spellcheck: 'false',
    autocomplete: 'off',
  });
  const rows = {};

  const say = (text, tone) => {
    status.textContent = text || '';
    status.className = 'theme-status' + (tone ? ' ' + tone : '');
  };
  const preview = () => applyThemeTokens(st.draft, nameInp.value.trim() || st.selected);

  function syncInputs(tokens) {
    THEME_FIELDS.forEach(([key]) => {
      if (!rows[key]) return;
      rows[key].color.value = tokens[key] || '#000000';
      rows[key].text.value = tokens[key] || '';
    });
  }

  THEME_FIELDS.forEach(([key, label]) => {
    const color = h('input', { type: 'color', value: st.draft[key] || '#000000', title: label });
    const text = h('input', { type: 'text', value: st.draft[key] || '', spellcheck: 'false', autocomplete: 'off' });
    color.addEventListener('input', () => {
      text.value = color.value;
      st.draft[key] = color.value;
      preview();
    });
    text.addEventListener('input', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        color.value = value;
        st.draft[key] = value;
        preview();
      }
    });
    text.addEventListener('blur', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        text.value = value;
        color.value = value;
        st.draft[key] = value;
        preview();
      } else {
        text.value = st.draft[key] || '';
      }
    });
    rows[key] = { color, text };
    editor.append(h('div', { class: 'theme-row' },
      h('span', { class: 'theme-key', text: label }), color, text));
  });

  const delBtn = h('button', {
    class: 'danger', text: 'Delete Custom Theme', id: 'themeDelete',
    onclick: () => {
      const name = nameInp.value.trim() || st.selected;
      if (st.builtin.has(name) || !st.themes[name] || (st.builtin.has(st.selected) && name === st.selected)) {
        say('Built-in presets cannot be deleted.', 'err');
        return;
      }
      PDC.confirm('Delete the custom theme \u201c' + name + '\u201d?', 'Delete', true).then((ok) => {
        if (!ok) return;
        PDC.api('/api/themes/delete', { name }).then((j) => {
          if (!j || !j.ok) { say((j && j.detail) || 'Could not delete theme.', 'err'); return; }
          st.themes = j.themes || st.themes;
          st.builtin = new Set(j.builtin_names || []);
          st.active = j.active_theme;
          st.project = j.project_theme || null;
          st.selected = j.active_theme;
          st.draft = { ...(st.themes[st.selected] || {}) };
          nameInp.value = st.builtin.has(st.selected) ? '' : st.selected;
          syncInputs(st.draft);
          callbacks.applyThemePayload(j, true);
          st.mode = 'engine';
          callbacks.renderGrid();
          delBtn.disabled = st.builtin.has(st.selected);
          say('Deleted ' + name + '. Active: ' + st.selected + '.', 'ok');
        }).catch(() => say('Could not delete theme.', 'err'));
      });
    },
  });

  const saveBtn = h('button', {
    class: 'primary', text: 'Save Custom Theme', id: 'themeSave',
    onclick: () => {
      const name = nameInp.value.trim();
      if (!name) { say('Enter a custom theme name first.', 'err'); nameInp.focus(); return; }
      const tokens = {};
      for (const key of THEME_TOKEN_KEYS) {
        const value = expandThemeHex(st.draft[key]);
        if (!value) { say('Invalid color for ' + key + '.', 'err'); return; }
        tokens[key] = value;
      }
      PDC.api('/api/themes/save', { name, tokens }).then((j) => {
        if (!j || !j.ok) { say((j && j.detail) || 'Could not save theme.', 'err'); return; }
        st.themes = j.themes || st.themes;
        st.builtin = new Set(j.builtin_names || []);
        st.active = j.active_theme;
        st.project = j.project_theme || null;
        st.selected = j.active_theme;
        st.draft = { ...(st.themes[st.selected] || tokens) };
        nameInp.value = st.selected;
        syncInputs(st.draft);
        callbacks.applyThemePayload(j, true);
        st.mode = 'engine';
        callbacks.renderGrid();
        delBtn.disabled = false;
        say('Saved and activated ' + st.selected + '.', 'ok');
      }).catch(() => say('Could not save theme.', 'err'));
    },
  });

  const importBox = h('textarea', {
    class: 'theme-import', id: 'themeImport',
    placeholder: '{"name":"my-theme","tokens":{"bg":"#101418", ...}}\nor just the ten-token object',
    spellcheck: 'false',
  });
  const importBtn = h('button', {
    text: 'Import / Paste JSON', id: 'themeImportBtn',
    onclick: () => {
      try {
        const parsed = JSON.parse(importBox.value || '{}');
        const tokens = parsed.tokens || parsed.theme || parsed;
        const clean = {};
        for (const key of THEME_TOKEN_KEYS) {
          const value = expandThemeHex(tokens[key]);
          if (!value) throw new Error('missing or invalid ' + key);
          clean[key] = value;
        }
        st.draft = clean;
        if (parsed.name) nameInp.value = String(parsed.name);
        syncInputs(clean);
        preview();
        say('Imported palette \u2014 review it, then Save Custom Theme.', 'ok');
      } catch (err) {
        say('Could not import: ' + (err && err.message ? err.message : 'invalid JSON'), 'err');
      }
    },
  });

  const hcChk = h('input', { type: 'checkbox', id: 'themeHighContrast', checked: !!initial.high_contrast });
  hcChk.addEventListener('change', () => {
    const on = !!hcChk.checked;
    say(on ? 'Turning on high contrast\u2026' : 'Turning off high contrast\u2026');
    callbacks.setHighContrast(on).then((j) => {
      if (!j || !j.ok) {
        hcChk.checked = !on;
        say((j && j.detail) || 'Could not change high contrast.', 'err');
        return;
      }
      st.themes = j.themes || st.themes;
      callbacks.applyThemePayload(j, st.mode === 'engine');
      say('High contrast ' + (on ? 'on' : 'off') + ' \u2014 WCAG AAA for every theme.', 'ok');
    });
  });
  const hcRow = h('label', { class: 'chk theme-hc', title: 'WCAG AAA contrast for any theme (GUI and TUI)' },
    hcChk, ' ', callbacks.hcLabel);

  const content = h('div', {},
    h('div', {
      class: 'theme-hint',
      text: 'GUI schemes paint their full crafted palette and save as gui_theme. '
        + 'Presets and custom palettes are shared with the terminal TUI. '
        + 'Edit any of the ten colors for a live preview.',
    }),
    hcRow,
    grid,
    h('div', { class: 'theme-hint', text: 'Active palette \u2014 ten shared tokens' }),
    editor,
    h('div', { class: 'theme-actions' }, nameInp, saveBtn, delBtn),
    status,
    h('div', { class: 'theme-hint', text: 'Import / Paste JSON' }),
    importBox,
    h('div', { class: 'theme-actions' }, importBtn));
  PDC.modal('Theme Manager & Custom Color Editor', content, [{ label: 'Close' }],
    { wide: true, onClose: () => callbacks.loadActiveTheme() });
  syncInputs(st.draft);
  callbacks.renderGrid(grid);
  if (!st.builtin.has(st.selected)) nameInp.value = st.selected;
  delBtn.disabled = st.builtin.has(st.selected);
  return { grid, nameInp, delBtn, say, syncInputs, clear };
}

function showThemeConflictDialog(j, sentRevision, onReload) {
  const expected = (j && j.expected_revision) || sentRevision || '';
  const current = (j && j.current_revision) || '';
  const revNote = (expected || current)
    ? ' (' + (expected ? expected.slice(0, 8) : '?') + ' \u2192 ' + (current ? current.slice(0, 8) : '?') + ')'
    : '';
  const detail = (j && j.detail) || PDC.t('settings.conflict.detail', null,
    'The config file changed since you loaded it. Reload before saving.');
  const body = h('div', { id: 'settingsConflictDialog' },
    h('p', { id: 'settingsConflictDetail', style: 'white-space:pre-wrap;margin:0 0 8px',
      text: detail + revNote }),
    h('p', { class: 'muted small-text', style: 'margin:0',
      text: PDC.t('settings.conflict.hint', null,
        'Another window or tab saved a newer config. Reload to get the latest values, then reapply your edit.') }));
  PDC.modal(PDC.t('settings.conflict.title', null, 'Settings conflict'), body, [
    { label: PDC.t('settings.conflict.reload', null, 'Reload'), primary: true, noPersona: true,
      onclick: () => { if (onReload) onReload(); } },
  ], { narrow: true });
}

function applyHighContrast(payload) {
  const root = document.documentElement;
  if (!payload.high_contrast) {
    root.removeAttribute('data-high-contrast');
    return;
  }
  root.setAttribute('data-high-contrast', 'true');
  const painted = root.dataset.themeName || '';
  const tokens = (payload.high_contrast_tokens || {})[painted];
  if (tokens) applyThemeTokens(tokens, painted);
}

function paintThemePayload(payload, explicitEngine, isCssScheme, lsGet, lsSet) {
  const active = payload.active_theme;
  const tokens = payload.themes[active];
  if (!tokens) return;
  const marker = lsGet('pedacito_theme', '') || '';
  const attr = document.documentElement.getAttribute('data-theme') || '';
  if (!explicitEngine) {
    if (isCssScheme(marker)) {
      clearThemeTokens();
      if (marker === 'slate') document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', marker);
      document.documentElement.dataset.themeName = marker;
      return;
    }
    if (!marker && isCssScheme(attr)) {
      clearThemeTokens();
      document.documentElement.dataset.themeName = attr;
      lsSet('pedacito_theme', attr);
      return;
    }
  }
  if (isCssScheme(active)) {
    const css = (!explicitEngine && isCssScheme(payload.gui_theme)) ? payload.gui_theme : active;
    clearThemeTokens();
    if (css === 'slate') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', css);
    document.documentElement.dataset.themeName = css;
    lsSet('pedacito_theme', css);
  } else {
    applyThemeTokens(tokens, active);
    document.documentElement.removeAttribute('data-theme');
    document.documentElement.dataset.themeName = active;
    lsSet('pedacito_theme', active);
  }
}

function applyThemePayloadHelper(payload, explicitEngine, isCssScheme, lsGet, lsSet) {
  if (!payload || !payload.themes) return;
  paintThemePayload(payload, explicitEngine, isCssScheme, lsGet, lsSet);
  applyHighContrast(payload);
}

export {
  THEME_FIELDS,
  THEME_TOKEN_KEYS,
  applyHighContrast,
  applyThemePayloadHelper,
  applyThemeTokens,
  buildThemeManagerUI,
  clearThemeTokens,
  expandThemeHex,
  openThemeManagerModal,
  showThemeConflictDialog,
  themeContrast,
  themeCssProperties,
};
