// pedacito gui view -- Workspace hierarchical file tree & line-numbered offline viewer (F-06).
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, render, useMemo, useState } from '../vendor.js';
import { $, PDC, S, copyText, emit, h, writeDraft } from '../app.js';
import { highlightCode } from './markdown.js';

function insertFileRef(rel, lineRange, snippet) {
  const el = $('input');
  const tag = lineRange ? ('@' + rel + ':' + lineRange) : ('@' + rel);
  let addition = tag + ' ';
  if (snippet) {
    addition = tag + '\n```\n' + snippet + '\n```\n';
  }
  const cur = (el ? el.value : (S.drafts[S.mode] || '')) || '';
  const sep = cur && !/\s$/.test(cur) ? ' ' : '';
  const next = cur + sep + addition;
  S.drafts[S.mode] = next;
  writeDraft(next);
  if (el) {
    el.value = next;
    el.focus();
    el.selectionStart = el.selectionEnd = next.length;
  }
  PDC.toast(PDC.t('gui.files.added_ref', { ref: tag }, 'Added ' + tag + ' to the chat input.'));
  emit();
}

function langFromPath(rel) {
  const m = /\.([A-Za-z0-9]+)$/.exec(String(rel || ''));
  return m ? m[1].toLowerCase() : '';
}

function FileViewerModalBody({ rel, data, onClose }) {
  const [selStart, setSelStart] = useState(null);
  const [selEnd, setSelEnd] = useState(null);
  const [copied, setCopied] = useState(false);
  const lines = useMemo(() => (
    data.binary ? [] : String(data.text || '').replace(/\r\n/g, '\n').split('\n')
  ), [data]);
  const lang = useMemo(() => langFromPath(rel), [rel]);

  if (data.binary) {
    return html`<div class="tip">${PDC.t('gui.files.binary', { bytes: PDC.fmtInt(data.size) }, 'Binary file \u2014 ' + PDC.fmtInt(data.size) + ' bytes. No text preview.')}</div>`;
  }

  const lo = selStart == null ? null : Math.min(selStart, selEnd == null ? selStart : selEnd);
  const hi = selStart == null ? null : Math.max(selStart, selEnd == null ? selStart : selEnd);
  const hasRange = lo !== null && hi !== null;
  const lineRange = hasRange ? (lo === hi ? ('L' + lo) : ('L' + lo + '-L' + hi)) : '';

  const onLineClick = (lineNo, e) => {
    if (e && e.shiftKey && selStart !== null) {
      setSelEnd(lineNo);
    } else {
      setSelStart(lineNo);
      setSelEnd(lineNo);
    }
  };

  const selectedText = () => {
    if (!hasRange) return lines.join('\n');
    return lines.slice(lo - 1, hi).join('\n');
  };

  const askAboutSelection = () => {
    const raw = selectedText();
    const bounded = raw.split('\n').slice(0, 80).join('\n').slice(0, 2500);
    insertFileRef(rel, lineRange, bounded);
    if (onClose) onClose();
  };

  const onCopy = () => {
    copyText(selectedText());
    setCopied(true);
    setTimeout(() => setCopied(false), 1400);
  };

  return html`
    <div class="fv-wrap">
      <div class="fv-toolbar">
        <button type="button" class="small" onClick=${() => { insertFileRef(rel); if (onClose) onClose(); }}>
          \u2295 ${PDC.t('gui.files.pin', null, 'Pin (@file)')}
        </button>
        <button type="button" class="small primary" disabled=${!hasRange}
                title=${PDC.t('gui.files.ask_sel_title', null, 'Click or Shift-click line numbers to select lines, then ask about them')}
                onClick=${askAboutSelection}>
          ${hasRange
            ? PDC.t('gui.files.ask_selection_range', { range: lineRange }, 'Ask about ' + lineRange)
            : PDC.t('gui.files.ask_selection', null, 'Ask about selection')}
        </button>
        <button type="button" class="small" onClick=${onCopy}>
          ${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}
        </button>
        <span class="muted small-text grow">
          ${hasRange
            ? PDC.t('gui.files.selected_lines', { range: lineRange }, 'Selected ' + lineRange + ' (Shift-click to extend)')
            : PDC.t('gui.files.click_line_hint', null, 'Click line numbers (Shift-click for range) to select')}
        </span>
      </div>
      <div class="pv fv-code">
        ${lines.map((ln, i) => {
          const lineNo = i + 1;
          const active = hasRange && lineNo >= lo && lineNo <= hi;
          return html`<div key=${lineNo} class=${'pv-line' + (active ? ' sel' : '')}>
            <button type="button" class="pv-n fv-n-btn"
                    title=${'Line ' + lineNo}
                    onClick=${(e) => onLineClick(lineNo, e)}>${String(lineNo)}</button>
            <span class="pv-t">${highlightCode(ln, lang)}</span>
          </div>`;
        })}
      </div>
      ${data.truncated ? html`<div class="muted small-text" style="margin-top:6px">${PDC.t('gui.files.truncated', null, 'Preview truncated at 600 KB.')}</div>` : null}
    </div>`;
}

function openFileViewer(rel) {
  if (!rel) return;
  PDC.api('/api/file?path=' + encodeURIComponent(rel)).then((j) => {
    if (j._status !== 200) {
      PDC.toast(j.detail || 'could not read ' + rel, true);
      return;
    }
    const mount = h('div', {});
    let modalHandle = null;
    modalHandle = PDC.modal(
      rel + ' \u00B7 ' + PDC.fmtInt(j.size) + ' bytes',
      mount,
      [{ label: PDC.t('common.close', null, 'Close') }],
      {
        wide: true,
        onClose: () => { render(null, mount); },
      }
    );
    render(html`<${FileViewerModalBody} rel=${rel} data=${j} onClose=${() => modalHandle && modalHandle.close()} />`, mount);
  });
}

function buildTree(paths) {
  const root = { name: '', path: '', dirs: new Map(), files: [] };
  for (const rel of paths) {
    const parts = String(rel).split('/').filter(Boolean);
    if (!parts.length) continue;
    let node = root;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const seg = parts[i];
      if (!node.dirs.has(seg)) {
        const p = node.path ? (node.path + '/' + seg) : seg;
        node.dirs.set(seg, { name: seg, path: p, dirs: new Map(), files: [] });
      }
      node = node.dirs.get(seg);
    }
    node.files.push({ name: parts[parts.length - 1], rel });
  }
  return root;
}

function countTreeFiles(node) {
  let n = node.files.length;
  for (const sub of node.dirs.values()) n += countTreeFiles(sub);
  return n;
}

function TreeBranch({ node, depth, expandedSet, forceOpen, onToggleDir, idxSet }) {
  const dirs = Array.from(node.dirs.values()).sort((a, b) => a.name.localeCompare(b.name));
  const files = node.files.slice().sort((a, b) => a.name.localeCompare(b.name));
  return [
    dirs.map((d) => {
      const isOpen = forceOpen || expandedSet.has(d.path);
      const count = countTreeFiles(d);
      return html`
        <div key=${'d:' + d.path} class="ft-dir-group">
          <div class="wsrow ft-dir" style=${'padding-left:' + (6 + depth * 12) + 'px'}
               onClick=${() => onToggleDir(d.path)}>
            <span class="ft-caret" aria-hidden="true">${isOpen ? '\u25BE' : '\u25B8'}</span>
            <span class="ws-base ft-dirname">${d.name}/</span>
            <span class="muted small-text">${count}</span>
          </div>
          ${isOpen ? html`<${TreeBranch} node=${d} depth=${depth + 1}
            expandedSet=${expandedSet} forceOpen=${forceOpen}
            onToggleDir=${onToggleDir} idxSet=${idxSet} />` : null}
        </div>`;
    }),
    files.map((f) => html`
      <div key=${'f:' + f.rel} class="wsrow ft-file" style=${'padding-left:' + (18 + depth * 12) + 'px'} title=${f.rel}>
        <button type="button" class="ws-open" title=${PDC.t('gui.files.open_title', null, 'Open in viewer')}
                onClick=${() => openFileViewer(f.rel)}>
          <span class="ws-base">${f.name}</span>
        </button>
        ${idxSet.has(f.rel) ? html`<span class="tag idx" title="in the index">indexed</span>` : null}
        <span class="grow"></span>
        <button type="button" class="ws-at" title=${'Insert @' + f.rel + ' into chat'}
                onClick=${() => insertFileRef(f.rel)}>@</button>
      </div>`),
  ];
}

function WorkspaceFilesView({ treeMode }) {
  const s = S.status;
  const idxSet = S.ws.indexedSet || new Set();
  const flt = (S.ws.filter || '').trim().toLowerCase();
  const all = S.ws.files || [];
  const shown = useMemo(() => (
    (flt ? all.filter((f) => f.toLowerCase().indexOf(flt) >= 0) : all).slice(0, 600)
  ), [all, flt]);
  const tree = useMemo(() => buildTree(shown), [shown]);
  const [expanded, setExpanded] = useState(() => new Set());

  const toggleDir = (dirPath) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(dirPath)) next.delete(dirPath);
      else next.add(dirPath);
      return next;
    });
  };
  const expandAll = () => {
    const next = new Set();
    const walk = (node) => {
      for (const d of node.dirs.values()) { next.add(d.path); walk(d); }
    };
    walk(tree);
    setExpanded(next);
  };
  const collapseAll = () => setExpanded(new Set());

  return [
    !S.statusLoaded ? html`<div key="body" class="tip">${PDC.t('gui.opening_workspace', null, 'Opening workspace\u2026')}</div>`
      : !s.root ? html`<div key="body" class="tip">Open a project to browse its files.</div>`
      : S.ws.loading && !all.length ? html`<div key="body" class="tip">Scanning the workspace\u2026</div>`
      : !shown.length ? html`<div key="body" class="tip">${all.length ? 'No file matches the filter.' : 'No files found.'}</div>`
      : html`<div key="body" class="ws-list ft-tree">
          <div class="ft-bar">
            <button type="button" class="ghost small"
                    title=${PDC.t('gui.files.expand_all', null, 'Expand all folders')}
                    onClick=${expandAll}>\u229E ${PDC.t('gui.files.expand_short', null, 'Expand')}</button>
            <button type="button" class="ghost small"
                    title=${PDC.t('gui.files.collapse_all', null, 'Collapse all folders')}
                    onClick=${collapseAll}>\u229F ${PDC.t('gui.files.collapse_short', null, 'Collapse')}</button>
          </div>
          <${TreeBranch} node=${tree} depth=${0} expandedSet=${expanded}
            forceOpen=${!!flt} onToggleDir=${toggleDir} idxSet=${idxSet} />
        </div>`,
    html`<div key="foot" class="muted small-text ws-foot" hidden=${!all.length}>
      ${'Showing ' + PDC.fmtInt(shown.length) + ' of ' + PDC.fmtInt(all.length) + ' files'
        + (S.ws.truncated ? ' \u00B7 scan capped at ' + PDC.fmtInt(all.length) : '')}
    </div>`,
  ];
}

export { WorkspaceFilesView, openFileViewer };
