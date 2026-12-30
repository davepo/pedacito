// pedacito gui view -- Unified Command Palette (Ctrl/Cmd+K, F-01).
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, useEffect, useMemo, useRef, useState } from '../vendor.js';
import { $, PDC, S, buildIndex, callSettings, emit, job, loadFiles, loadPlan, loadSnapshot, newGuiSession, newThread, refreshState, setHighContrast, setThinkingLevel, switchProfile, writeDraft } from '../app.js';
import { openBenchmarks } from './benchmarks.js';
import { openFileViewer } from './file_viewer.js';
import { openIndexScopeModal } from './index_scope.js';
import { openCheckpointsDialog, openGitDialog } from './review.js';
import { openRunnerDrawer } from './runner_drawer.js';
import { openVisualDebugModal } from './visual_debug.js';
import { openSecurityModeModal } from './security.js';
import { openImportDialog, openRecipesDialog, openSensorsDialog } from './dialogs.js';
import { mobilePrefLabel, nextViewModePref, openPairPhoneModal, setViewModePref } from './mobile.js';

function fuzzyScore(query, text) {
  const q = String(query || '').trim().toLowerCase();
  const t = String(text || '').toLowerCase();
  if (!q) return 1;
  const subIdx = t.indexOf(q);
  if (subIdx >= 0) {
    return 1000 - subIdx * 2 - (t.length - q.length) * 0.1;
  }
  let qi = 0;
  let score = 0;
  let prev = -2;
  for (let ti = 0; ti < t.length && qi < q.length; ti += 1) {
    if (t[ti] === q[qi]) {
      score += (ti === prev + 1) ? 15 : 5;
      if (ti === 0 || /[\s/_.-]/.test(t[ti - 1])) score += 8;
      prev = ti;
      qi += 1;
    }
  }
  return qi === q.length ? score : -1;
}

function pinFileFromPalette(rel) {
  const el = $('input');
  const tok = '@' + rel + ' ';
  const cur = (el ? el.value : (S.drafts[S.mode] || '')) || '';
  const sep = cur && !/\s$/.test(cur) ? ' ' : '';
  const next = cur + sep + tok;
  S.drafts[S.mode] = next;
  writeDraft(next);
  if (el) {
    el.value = next;
    el.focus();
    el.selectionStart = el.selectionEnd = next.length;
  }
  PDC.toast('Pinned @' + rel);
  emit();
}

function openExternalRoots() {
  if (!S.status.root) {
    PDC.toast(PDC.t('gui.palette.need_project', null, 'Open a project first.'), true);
    return;
  }
  const el = $('externalRoots');
  if (el) {
    el.open = true;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  } else {
    PDC.toast('External Roots & Grants unavailable.', true);
  }
}

function clearPlanAction() {
  if (!S.status.root || !(S.plan && S.plan.exists)) {
    PDC.toast(PDC.t('gui.plan.none', null, 'There is no active plan to clear.'), true);
    return;
  }
  PDC.api('/api/plan/clear', {}).then((j) => {
    if (j && j.ok) {
      S.plan = { path: '', exists: false, text: '', tasks: [], mtime: 0 };
      if (S.status) S.status.plan_issues = [];
      if (S.ui) S.ui.planEditing = false;
      PDC.toast(PDC.t('gui.plan.cleared', null, 'Plan cleared.'));
      emit();
      loadPlan();
    } else {
      PDC.toast((j && j.detail) || PDC.t('gui.plan.clear_error', null,
        'Could not clear plan.'), true);
    }
  }, () => {
    // WP-9905A: a transport failure (server restart, protect-config child
    // handoff) must toast and leave the pane state untouched — never a dead
    // click with stale plan state.
    PDC.toast(PDC.t('gui.plan.clear_error', null, 'Could not clear the plan.'),
      true);
    emit();
  });
}

let palettePrevFocus = null;

function openPalette() {
  if (!S.ui.paletteOpen && typeof document !== 'undefined') {
    palettePrevFocus = document.activeElement;
  }
  S.ui.paletteOpen = true;
  if (S.status.root && !(S.ws.files || []).length) loadFiles();
  emit();
}

function closePalette(opts) {
  if (!S.ui.paletteOpen) return;
  S.ui.paletteOpen = false;
  emit();
  const shouldRestore = !opts || opts.restoreFocus !== false;
  const target = palettePrevFocus;
  palettePrevFocus = null;
  if (shouldRestore && target && target.isConnected && typeof target.focus === 'function') {
    setTimeout(() => { try { target.focus({ preventScroll: true }); } catch (e) {} }, 0);
  }
}

function CommandPalette() {
  const open = !!S.ui.paletteOpen;
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const [sessions, setSessions] = useState([]);
  const inputRef = useRef(null);
  const listRef = useRef(null);

  useEffect(() => {
    if (!open) {
      setQuery('');
      setActiveIdx(0);
      return;
    }
    if (S.status.root) {
      PDC.api('/api/sessions').then((j) => {
        if (j && j.ok) setSessions(j.sessions || []);
      }, () => {});
      if (!(S.ws.files || []).length) loadFiles();
    } else {
      setSessions([]);
    }
    setTimeout(() => {
      if (inputRef.current) inputRef.current.focus();
    }, 10);
  }, [open]);

  const s = S.status || {};
  const busy = !!job();

  const allItems = useMemo(() => {
    const items = [];
    const grpAction = PDC.t('gui.palette.group.actions', null, 'Quick Actions');
    const grpProfile = PDC.t('gui.palette.group.profiles', null, 'Model Profiles');
    const grpThink = PDC.t('gui.palette.group.thinking', null, 'Thinking Level');
    const grpSession = PDC.t('gui.palette.group.sessions', null, 'Saved Sessions');
    const grpFiles = PDC.t('gui.palette.group.files', null, 'Project Files');

    items.push(
      { id: 'act-runner', group: grpAction, label: PDC.t('gui.palette.runner', null, 'Open Command Runner / Terminal'), hint: 'Run & background processes', run: openRunnerDrawer },
      { id: 'act-settings', group: grpAction, label: PDC.t('gui.palette.settings', null, 'Open Settings'), hint: 'Profiles, MCP, API keys', run: () => callSettings() },
      { id: 'act-scope', group: grpAction, label: PDC.t('gui.palette.index_scope', null, 'Index Scope (.pedacitoignore)'), hint: 'Configure ignored folders', disabled: !s.root, run: openIndexScopeModal },
      { id: 'act-index', group: grpAction, label: PDC.t('gui.palette.quick_index', null, 'Quick Index (no summaries)'), hint: 'Rebuild structural index', disabled: busy || !s.root, run: () => buildIndex(false) },
      { id: 'act-clear-plan', group: grpAction, label: PDC.t('gui.palette.clear_plan', null, 'Clear Plan'), hint: 'Archive active PLAN.md', disabled: busy || !s.root || !(S.plan && S.plan.exists), run: clearPlanAction },
      { id: 'act-checkpoints', group: grpAction, label: PDC.t('gui.palette.checkpoints', null, 'Checkpoints / Undo'), hint: 'Inspect or restore snapshots', disabled: !s.root, run: openCheckpointsDialog },
      // WP-9903: strictly on-demand visual debugging entry (Invariant 7: the
      // default coding screen renders zero visual-debug controls).
      { id: 'act-visual-debug', group: grpAction, label: PDC.t('gui.palette.visual_debug', null, 'Visual Debugging (Element Capture & Replay)'), hint: PDC.t('gui.palette.visual_debug_hint', null, 'Capture element, redacted preview, before/after replay'), disabled: !s.root, run: () => openVisualDebugModal() },
      // Slice 5B: strictly on-demand Security Mode scan (Invariant 7: no
      // default-screen widgets; opened only from here or the More menu).
      { id: 'act-security-mode', group: grpAction, label: PDC.t('gui.securityMode.palette', null, 'Security Mode (Local Defense Scan)'), hint: PDC.t('gui.securityMode.palette_hint', null, 'Local, offline, defensive-only scan; needs explicit scope confirmation'), disabled: !s.root, run: () => openSecurityModeModal() },
      { id: 'act-git', group: grpAction, label: PDC.t('gui.palette.git', null, 'Git: Commit & PR Draft'), hint: 'Stage, secret-scan, commit', disabled: !s.root, run: openGitDialog },
      { id: 'act-bench', group: grpAction, label: PDC.t('gui.palette.benchmarks', null, 'Benchmarks'), hint: 'Run diagnostics', run: openBenchmarks },
      { id: 'act-new-tab', group: grpAction, label: PDC.t('gui.palette.new_tab', null, 'New Session Tab'), hint: 'Open isolated GUI tab', run: newGuiSession },
      { id: 'act-new-thread', group: grpAction, label: PDC.t('gui.palette.new_thread', null, 'New Conversation Thread'), hint: 'Start fresh thread', disabled: busy, run: newThread },
      { id: 'act-hc', group: grpAction, label: PDC.t('gui.palette.high_contrast', null, 'Toggle High-Contrast Theme'), hint: s.gui_high_contrast ? 'Currently ON' : 'Currently OFF', run: () => setHighContrast(!s.gui_high_contrast) },
      { id: 'act-roots', group: grpAction, label: PDC.t('gui.palette.external_roots', null, 'External Roots & Grants'), hint: 'Manage allowed folders & active grants', disabled: !s.root, run: openExternalRoots },
      // WP-9904: rationale memory, deterministic sensors and safe import.
      { id: 'act-recipes', group: grpAction, label: PDC.t('gui.palette.recipes', null, 'Project Recipes (rationale memory)'), hint: 'Verify, retire, promote fixes', disabled: !s.root, run: openRecipesDialog },
      { id: 'act-sensors', group: grpAction, label: PDC.t('gui.palette.sensors', null, 'Rules \u2192 Deterministic Sensors'), hint: 'Promote rules, run sensors', disabled: !s.root, run: openSensorsDialog },
      { id: 'act-import', group: grpAction, label: PDC.t('gui.palette.import', null, 'Import with Dry-Run Preview'), hint: 'Claude/Cursor/MCP \u2192 Pedacito', disabled: !s.root, run: openImportDialog },
      { id: 'act-pair-phone', group: grpAction, label: PDC.t('gui.palette.pair_phone', null, 'Pair Phone (QR + 6-digit code)'), hint: 'Follow this workspace from a phone (view-only)', run: openPairPhoneModal },
      { id: 'act-view-mode', group: grpAction, label: mobilePrefLabel(), hint: 'Compact phone layout or desktop view', run: () => setViewModePref(nextViewModePref()) }
    );

    const activeProf = s.profile || s.default_profile || '';
    const models = s.profile_models || {};
    const org = PDC.organizeProfiles ? PDC.organizeProfiles(s) : { groups: { local: s.profiles || [], hosted: [], image: [] } };
    const orderedProfs = [].concat(org.groups.local || [], org.groups.hosted || [], org.groups.image || []);
    orderedProfs.forEach((p) => {
      const m = models[p] || '';
      items.push({
        id: 'prof-' + p,
        group: grpProfile,
        label: p + (p === activeProf ? ' (active)' : ''),
        hint: m || 'Switch model profile',
        disabled: busy && !!s.root,
        run: () => switchProfile(p),
      });
    });

    const spec = s.thinking_spec || {};
    const tOpts = Array.isArray(spec.options) ? spec.options : [];
    const curThink = String(s.thinking_effective || s.thinking_level || 'default').toLowerCase();
    if (spec.mode && spec.mode !== 'none' && tOpts.length) {
      tOpts.forEach((lvl) => {
        items.push({
          id: 'think-' + lvl,
          group: grpThink,
          label: 'Thinking: ' + lvl + (lvl === curThink ? ' (active)' : ''),
          hint: spec.ui_hint || 'Set session thinking level',
          disabled: busy,
          run: () => setThinkingLevel(lvl),
        });
      });
    }

    (sessions || []).slice(0, 25).forEach((row) => {
      items.push({
        id: 'sess-' + row.session_id,
        group: grpSession,
        label: row.title || row.session_id,
        hint: (row.mode || 'chat') + ' \u00B7 ' + row.session_id,
        run: () => {
          PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/open', {}).then((j) => {
            if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not open session.', true); return; }
            PDC.toast('Session opened (' + (j.turns || 0) + ' turns).');
            loadSnapshot();
          });
        },
      });
    });

    (S.ws.files || []).slice(0, 600).forEach((rel) => {
      items.push({
        id: 'file-' + rel,
        group: grpFiles,
        label: rel,
        hint: PDC.t('gui.palette.open_file_hint', null, 'Open in viewer'),
        filePath: rel,
        run: () => openFileViewer(rel),
      });
    });

    return items;
  }, [s.root, s.profile, s.default_profile, s.gui_high_contrast, s.thinking_level, s.thinking_effective, s.thinking_spec, s.profiles, S.plan, S.ws.files, sessions, busy]);

  const filtered = useMemo(() => {
    const q = query.trim();
    if (!q) {
      // Keep file list compact when query is empty so actions/profiles/sessions show cleanly.
      const out = [];
      let fileCount = 0;
      for (const it of allItems) {
        if (it.filePath) {
          if (fileCount >= 12) continue;
          fileCount += 1;
        }
        out.push(it);
      }
      return out;
    }
    const scored = [];
    for (const it of allItems) {
      const sc = Math.max(
        fuzzyScore(q, it.label),
        fuzzyScore(q, it.group + ' ' + it.label + ' ' + (it.hint || '')) * 0.85
      );
      if (sc > 0) scored.push({ it, sc });
    }
    scored.sort((a, b) => b.sc - a.sc);
    return scored.slice(0, 60).map((x) => x.it);
  }, [allItems, query]);

  useEffect(() => {
    setActiveIdx((idx) => Math.max(0, Math.min(idx, Math.max(0, filtered.length - 1))));
  }, [filtered.length]);

  useEffect(() => {
    if (!open || !listRef.current) return;
    const activeEl = listRef.current.querySelector('[data-pal-idx="' + activeIdx + '"]');
    if (activeEl && activeEl.scrollIntoView) activeEl.scrollIntoView({ block: 'nearest' });
  }, [activeIdx, open]);

  if (!open) return null;

  const executeItem = (it) => {
    if (!it || it.disabled) return;
    closePalette({ restoreFocus: false });
    try { it.run(); } catch (e) {
      PDC.toast((e && e.message) || 'Action failed.', true);
    }
  };

  const onKeyDown = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      closePalette();
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (filtered.length) setActiveIdx((activeIdx + 1) % filtered.length);
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (filtered.length) setActiveIdx((activeIdx - 1 + filtered.length) % filtered.length);
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (filtered[activeIdx]) executeItem(filtered[activeIdx]);
    }
  };

  let lastGroup = '';

  return html`
    <div class="overlay pal-overlay" id="cmdPaletteOverlay"
         onMouseDown=${(e) => { if (e.target === e.currentTarget) closePalette(); }}>
      <div class="modal pal-modal" role="dialog" aria-modal="true"
           aria-label=${PDC.t('gui.palette.aria', null, 'Command Palette')}
           onKeyDown=${onKeyDown}>
        <div class="pal-head">
          <span class="pal-icon" aria-hidden="true">\u2318</span>
          <input type="text" id="cmdPaletteInput" ref=${inputRef}
                 class="grow pal-input"
                 value=${query}
                 placeholder=${PDC.t('gui.palette.placeholder', null, 'Type a command, profile, thinking level, session, or file\u2026')}
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => { setQuery(e.target.value); setActiveIdx(0); }} />
          <button type="button" class="ghost small" onClick=${closePalette}>\u2715</button>
        </div>
        <div class="pal-list" ref=${listRef} role="listbox">
          ${!filtered.length ? html`
            <div class="tip">${PDC.t('gui.palette.empty', null, 'No matching commands or files.')}</div>`
            : filtered.map((it, idx) => {
              const showGroup = it.group !== lastGroup;
              lastGroup = it.group;
              return [
                showGroup ? html`<div key=${'g:' + it.group + ':' + idx} class="pal-group">${it.group}</div>` : null,
                html`<div key=${it.id} data-pal-idx=${idx} role="option"
                          aria-selected=${idx === activeIdx ? 'true' : 'false'}
                          class=${'pal-item' + (idx === activeIdx ? ' on' : '') + (it.disabled ? ' disabled' : '')}
                          onMouseEnter=${() => setActiveIdx(idx)}
                          onClick=${() => executeItem(it)}>
                  <span class="pal-label ellip">${it.label}</span>
                  <span class="pal-hint ellip muted small-text">${it.hint || ''}</span>
                  ${it.filePath ? html`
                    <button type="button" class="ghost small pal-pin"
                            title=${'Pin @' + it.filePath}
                            onClick=${(ev) => { ev.stopPropagation(); closePalette(); pinFileFromPalette(it.filePath); }}>@</button>` : null}
                </div>`,
              ];
            })}
        </div>
        <div class="pal-foot muted small-text">
          <span>\u2191\u2193 ${PDC.t('gui.palette.nav', null, 'navigate')}</span>
          <span>Enter ${PDC.t('gui.palette.run', null, 'run')}</span>
          <span>Esc ${PDC.t('gui.palette.close', null, 'close')}</span>
        </div>
      </div>
    </div>`;
}

export { CommandPalette, openPalette, closePalette, fuzzyScore, openVisualDebugModal, openSecurityModeModal };
