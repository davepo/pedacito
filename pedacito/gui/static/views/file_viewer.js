// pedacito gui view -- Workspace hierarchical file tree & line-numbered offline viewer (F-06).
// Virtualized tree & file viewer (WP-9303): bounded DOM for 10k+ files/lines.
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, render, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../vendor.js';
import { $, PDC, S, copyText, emit, h, writeDraft } from '../app.js';
import { highlightCode } from './markdown.js';
import {
  captureScrollAnchor,
  computeVirtualWindow,
  ensureIndexVisible,
  reconcileTreeRename,
  renameWorkspaceFile,
  resolveAnchoredScrollTop,
  stepLinearSelection,
} from './workspace.js';

const TREE_ROW_HEIGHT = 24;
const TREE_OVERSCAN = 12;
const VIEWER_LINE_HEIGHT = 18;
const VIEWER_OVERSCAN = 16;

function _fastNameCmp(a, b) {
  const an = String(a && a.name || '');
  const bn = String(b && b.name || '');
  const al = an.toLowerCase();
  const bl = bn.toLowerCase();
  if (al < bl) return -1;
  if (al > bl) return 1;
  if (an < bn) return -1;
  if (an > bn) return 1;
  return 0;
}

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
  const [activeLine, setActiveLine] = useState(null);
  const [copied, setCopied] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportH, setViewportH] = useState(420);

  const scrollRef = useRef(null);
  const scrollTopRef = useRef(0);
  const anchorRef = useRef({ id: 'L1', offset: 0, index: 0 });

  const lines = useMemo(() => (
    data.binary ? [] : String(data.text || '').replace(/\r\n/g, '\n').split('\n')
  ), [data]);
  const lang = useMemo(() => langFromPath(rel), [rel]);

  const filteredIndices = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return null;
    const out = [];
    for (let i = 0; i < lines.length; i += 1) {
      if (lines[i].toLowerCase().indexOf(q) >= 0) out.push(i);
    }
    return out;
  }, [lines, searchQuery]);

  const totalRows = filteredIndices ? filteredIndices.length : lines.length;

  const visibleRowAt = (idx) => {
    const rawIdx = filteredIndices ? filteredIndices[idx] : idx;
    return {
      id: 'L' + (rawIdx + 1),
      lineNo: rawIdx + 1,
      text: lines[rawIdx] || '',
    };
  };

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return undefined;
    const measure = () => {
      if (el.clientHeight > 0) setViewportH(el.clientHeight);
    };
    measure();
    if (typeof ResizeObserver === 'function') {
      const ro = new ResizeObserver(measure);
      ro.observe(el);
      return () => ro.disconnect();
    }
    return undefined;
  }, [totalRows, data.binary]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el || data.binary) return;
    if (!totalRows) {
      scrollTopRef.current = 0;
      el.scrollTop = 0;
      setScrollTop(0);
      return;
    }
    let anchorIdx = -1;
    const a = anchorRef.current;
    if (a && a.id && a.id.startsWith('L')) {
      const targetLineNo = parseInt(a.id.slice(1), 10);
      if (targetLineNo > 0) {
        if (!filteredIndices) {
          if (targetLineNo <= lines.length) anchorIdx = targetLineNo - 1;
        } else {
          anchorIdx = filteredIndices.indexOf(targetLineNo - 1);
        }
      }
    }
    const maxScroll = Math.max(0, totalRows * VIEWER_LINE_HEIGHT - viewportH);
    let nextTop = Math.max(0, Math.min(maxScroll, scrollTopRef.current));
    if (anchorIdx >= 0) {
      nextTop = Math.max(0, Math.min(maxScroll, anchorIdx * VIEWER_LINE_HEIGHT + (a.offset || 0)));
    }
    if (Math.abs(el.scrollTop - nextTop) > 1) el.scrollTop = nextTop;
    scrollTopRef.current = nextTop;
    if (Math.abs(scrollTop - nextTop) > 0.5) setScrollTop(nextTop);
  }, [lines, filteredIndices, viewportH, data.binary]);

  if (data.binary) {
    return html`<div class="tip">${PDC.t('gui.files.binary', { bytes: PDC.fmtInt(data.size) }, 'Binary file \u2014 ' + PDC.fmtInt(data.size) + ' bytes. No text preview.')}</div>`;
  }

  const win = computeVirtualWindow({
    totalCount: totalRows,
    scrollTop,
    viewportHeight: viewportH,
    rowHeight: VIEWER_LINE_HEIGHT,
    overscan: VIEWER_OVERSCAN,
  });

  const lo = selStart == null ? null : Math.min(selStart, selEnd == null ? selStart : selEnd);
  const hi = selStart == null ? null : Math.max(selStart, selEnd == null ? selStart : selEnd);
  const hasRange = lo !== null && hi !== null;
  const lineRange = hasRange ? (lo === hi ? ('L' + lo) : ('L' + lo + '-L' + hi)) : '';

  const onLineClick = (lineNo, e) => {
    setActiveLine(lineNo);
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

  const onViewerScroll = (e) => {
    const el = e.currentTarget;
    const nextTop = el.scrollTop || 0;
    scrollTopRef.current = nextTop;
    const idx = totalRows ? Math.max(0, Math.min(totalRows - 1, Math.floor(nextTop / VIEWER_LINE_HEIGHT))) : 0;
    if (totalRows) {
      const row = visibleRowAt(idx);
      anchorRef.current = {
        id: row.id,
        offset: Math.max(0, nextTop - idx * VIEWER_LINE_HEIGHT),
        index: idx,
      };
    }
    setScrollTop(nextTop);
  };

  const onViewerKeyDown = (e) => {
    if (!totalRows) return;
    const key = e.key;
    if (
      key !== 'ArrowDown' && key !== 'ArrowUp' && key !== 'Home'
      && key !== 'End' && key !== 'PageDown' && key !== 'PageUp' && key !== 'Enter'
    ) {
      return;
    }
    if (key === 'Enter') {
      e.preventDefault();
      if (e.shiftKey && hasRange) {
        askAboutSelection();
        return;
      }
      const lineNo = activeLine || visibleRowAt(win.start).lineNo;
      setActiveLine(lineNo);
      setSelStart(lineNo);
      setSelEnd(lineNo);
      return;
    }
    e.preventDefault();
    let curVisIdx = -1;
    if (activeLine != null) {
      curVisIdx = filteredIndices ? filteredIndices.indexOf(activeLine - 1) : (activeLine - 1);
    }
    let nextVisIdx = curVisIdx >= 0 ? curVisIdx : 0;
    const pageStep = Math.max(1, Math.floor(viewportH / VIEWER_LINE_HEIGHT) - 1);
    if (key === 'Home') nextVisIdx = 0;
    else if (key === 'End') nextVisIdx = totalRows - 1;
    else if (key === 'ArrowDown') nextVisIdx = curVisIdx < 0 ? 0 : Math.min(totalRows - 1, curVisIdx + 1);
    else if (key === 'ArrowUp') nextVisIdx = curVisIdx < 0 ? totalRows - 1 : Math.max(0, curVisIdx - 1);
    else if (key === 'PageDown') nextVisIdx = Math.min(totalRows - 1, (curVisIdx < 0 ? 0 : curVisIdx) + pageStep);
    else if (key === 'PageUp') nextVisIdx = Math.max(0, (curVisIdx < 0 ? 0 : curVisIdx) - pageStep);

    const nextRow = visibleRowAt(nextVisIdx);
    setActiveLine(nextRow.lineNo);
    if (e.shiftKey && selStart !== null) {
      setSelEnd(nextRow.lineNo);
    } else {
      setSelStart(nextRow.lineNo);
      setSelEnd(nextRow.lineNo);
    }
    const nextTop = ensureIndexVisible(nextVisIdx, scrollTopRef.current, viewportH, VIEWER_LINE_HEIGHT);
    const el = scrollRef.current;
    if (el && Math.abs(el.scrollTop - nextTop) > 0.5) el.scrollTop = nextTop;
    scrollTopRef.current = nextTop;
    anchorRef.current = {
      id: nextRow.id,
      offset: 0,
      index: nextVisIdx,
    };
    setScrollTop(nextTop);
  };

  const renderedRows = [];
  for (let i = win.start; i < win.end; i += 1) {
    const row = visibleRowAt(i);
    const lineNo = row.lineNo;
    const active = hasRange && lineNo >= lo && lineNo <= hi;
    const isCursor = activeLine === lineNo;
    renderedRows.push(html`
      <div key=${lineNo}
           data-line=${lineNo}
           data-row-index=${i}
           aria-selected=${active ? 'true' : 'false'}
           class=${'pv-line' + (active ? ' sel' : '') + (isCursor ? ' fv-cur' : '')}
           style=${'height:' + VIEWER_LINE_HEIGHT + 'px;min-height:' + VIEWER_LINE_HEIGHT + 'px;box-sizing:border-box;'}>
        <button type="button" class="pv-n fv-n-btn"
                title=${'Line ' + lineNo}
                onClick=${(e) => onLineClick(lineNo, e)}>${String(lineNo)}</button>
        <span class="pv-t">${highlightCode(row.text, lang)}</span>
      </div>`);
  }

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
        <input type="text" class="fv-search"
               placeholder=${PDC.t('gui.files.search_lines_ph', null, 'filter lines\u2026')}
               spellcheck="false"
               value=${searchQuery}
               oninput=${(e) => { setSearchQuery(e.target.value); }}
               style="min-width:120px;max-width:220px;font-size:12px;" />
        <span class="muted small-text grow">
          ${filteredIndices
            ? PDC.fmtInt(totalRows) + ' / ' + PDC.fmtInt(lines.length) + ' lines'
            : (hasRange
              ? PDC.t('gui.files.selected_lines', { range: lineRange }, 'Selected ' + lineRange + ' (Shift-click to extend)')
              : PDC.t('gui.files.click_line_hint', null, 'Click line numbers (Shift-click for range) to select'))}
        </span>
      </div>
      <div class="pv fv-code"
           ref=${scrollRef}
           tabIndex="0"
           role="listbox"
           aria-label=${'File content for ' + rel}
           onScroll=${onViewerScroll}
           onKeyDown=${onViewerKeyDown}>
        <div class="fv-spacer-top" aria-hidden="true"
             style=${'height:' + win.topPad + 'px;flex:none;'}></div>
        ${renderedRows}
        <div class="fv-spacer-bottom" aria-hidden="true"
             style=${'height:' + win.bottomPad + 'px;flex:none;'}></div>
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
  const root = { name: '', path: '', dirs: new Map(), files: [], fileCount: 0, sortedDirs: [], sortedFiles: [] };
  for (const rel of paths) {
    const parts = String(rel).split('/').filter(Boolean);
    if (!parts.length) continue;
    let node = root;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const seg = parts[i];
      if (!node.dirs.has(seg)) {
        const p = node.path ? (node.path + '/' + seg) : seg;
        node.dirs.set(seg, { name: seg, path: p, dirs: new Map(), files: [], fileCount: 0, sortedDirs: [], sortedFiles: [] });
      }
      node = node.dirs.get(seg);
    }
    node.files.push({ name: parts[parts.length - 1], rel });
  }
  const postOrder = [];
  const stack = [root];
  while (stack.length) {
    const cur = stack.pop();
    postOrder.push(cur);
    for (const sub of cur.dirs.values()) stack.push(sub);
  }
  for (let i = postOrder.length - 1; i >= 0; i -= 1) {
    const cur = postOrder[i];
    cur.sortedDirs = Array.from(cur.dirs.values()).sort(_fastNameCmp);
    cur.sortedFiles = cur.files.slice().sort(_fastNameCmp);
    let count = cur.sortedFiles.length;
    for (const sub of cur.sortedDirs) count += sub.fileCount;
    cur.fileCount = count;
  }
  return root;
}

function countTreeFiles(node) {
  if (!node) return 0;
  if (typeof node.fileCount === 'number' && (node.fileCount > 0 || (!node.dirs.size && !node.files.length))) {
    return node.fileCount;
  }
  let n = node.files.length;
  for (const sub of node.dirs.values()) n += countTreeFiles(sub);
  return n;
}

function flattenVisibleTree(rootNode, expandedSet, forceOpen, idxSet) {
  const rows = [];
  if (!rootNode) return rows;
  const exp = expandedSet instanceof Set ? expandedSet : new Set();
  const idx = idxSet instanceof Set ? idxSet : new Set();
  const stack = [];
  const pushChildren = (node, depth) => {
    const files = node.sortedFiles || node.files.slice().sort(_fastNameCmp);
    for (let i = files.length - 1; i >= 0; i -= 1) {
      const f = files[i];
      stack.push({
        kind: 'file',
        id: 'f:' + f.rel,
        rel: f.rel,
        name: f.name,
        depth,
        parentPath: node.path || '',
        indexed: idx.has(f.rel),
      });
    }
    const dirs = node.sortedDirs || Array.from(node.dirs.values()).sort(_fastNameCmp);
    for (let i = dirs.length - 1; i >= 0; i -= 1) {
      const d = dirs[i];
      stack.push({
        kind: 'dir',
        id: 'd:' + d.path,
        path: d.path,
        name: d.name,
        depth,
        parentPath: node.path || '',
        isOpen: !!(forceOpen || exp.has(d.path)),
        count: typeof d.fileCount === 'number' ? d.fileCount : countTreeFiles(d),
        node: d,
      });
    }
  };
  pushChildren(rootNode, 0);
  while (stack.length) {
    const item = stack.pop();
    if (item.kind === 'dir') {
      const node = item.node;
      delete item.node;
      rows.push(item);
      if (item.isOpen && node) pushChildren(node, item.depth + 1);
    } else {
      rows.push(item);
    }
  }
  return rows;
}

function WorkspaceFilesView({ treeMode }) {
  const s = S.status;
  const idxSet = S.ws.indexedSet || new Set();
  const flt = (S.ws.filter || '').trim().toLowerCase();
  const all = S.ws.files || [];
  const monorepo = S.ws.monorepo || (s && s.monorepo) || null;
  const monorepoPkgs = (monorepo && Array.isArray(monorepo.packages)) ? monorepo.packages : [];

  const shown = useMemo(() => (
    flt ? all.filter((f) => f.toLowerCase().indexOf(flt) >= 0) : all
  ), [all, flt]);
  const tree = useMemo(() => buildTree(shown), [shown]);

  const [expanded, setExpanded] = useState(() => (
    S.ws.expandedDirs instanceof Set ? new Set(S.ws.expandedDirs) : new Set()
  ));
  const [selectedId, setSelectedId] = useState(() => String(S.ws.selectedId || ''));
  const [scrollTop, setScrollTop] = useState(() => Number(S.ws.scrollTop || 0));
  const [viewportH, setViewportH] = useState(360);

  const scrollRef = useRef(null);
  const scrollTopRef = useRef(Number(S.ws.scrollTop || 0));
  const anchorRef = useRef(S.ws.scrollAnchor || null);

  useEffect(() => {
    if (S.ws.expandedDirs instanceof Set && S.ws.expandedDirs !== expanded) {
      setExpanded(new Set(S.ws.expandedDirs));
    }
  }, [S.ws.expandedDirs]);

  useEffect(() => {
    const nextSel = String(S.ws.selectedId || '');
    if (nextSel !== selectedId) setSelectedId(nextSel);
  }, [S.ws.selectedId]);

  const flatRows = useMemo(
    () => flattenVisibleTree(tree, expanded, !!flt, idxSet),
    [tree, expanded, flt, idxSet]
  );

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return undefined;
    const measure = () => {
      if (el.clientHeight > 0) setViewportH(el.clientHeight);
    };
    measure();
    if (typeof ResizeObserver === 'function') {
      const ro = new ResizeObserver(measure);
      ro.observe(el);
      return () => ro.disconnect();
    }
    return undefined;
  }, [flatRows.length]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const nextTop = resolveAnchoredScrollTop(
      flatRows,
      anchorRef.current,
      scrollTopRef.current,
      TREE_ROW_HEIGHT,
      viewportH,
      (r) => r.id,
      selectedId
    );
    if (Math.abs(el.scrollTop - nextTop) > 1) el.scrollTop = nextTop;
    scrollTopRef.current = nextTop;
    S.ws.scrollTop = nextTop;
    if (flatRows.length) {
      anchorRef.current = captureScrollAnchor(flatRows, nextTop, TREE_ROW_HEIGHT, (r) => r.id);
      S.ws.scrollAnchor = anchorRef.current;
    }
    if (Math.abs(scrollTop - nextTop) > 0.5) setScrollTop(nextTop);
  }, [flatRows, viewportH]);

  const updateSelected = (nextId) => {
    setSelectedId(nextId);
    S.ws.selectedId = nextId;
  };

  const toggleDir = (dirPath) => {
    if (flatRows.length) {
      anchorRef.current = captureScrollAnchor(flatRows, scrollTopRef.current, TREE_ROW_HEIGHT, (r) => r.id);
      S.ws.scrollAnchor = anchorRef.current;
    }
    updateSelected('d:' + dirPath);
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(dirPath)) next.delete(dirPath);
      else next.add(dirPath);
      S.ws.expandedDirs = next;
      return next;
    });
  };

  const expandAll = () => {
    const next = new Set();
    const stack = [tree];
    while (stack.length) {
      const cur = stack.pop();
      for (const d of cur.dirs.values()) {
        next.add(d.path);
        stack.push(d);
      }
    }
    S.ws.expandedDirs = next;
    setExpanded(next);
  };

  const collapseAll = () => {
    const next = new Set();
    S.ws.expandedDirs = next;
    setExpanded(next);
  };

  const onTreeScroll = (e) => {
    const el = e.currentTarget;
    const nextTop = el.scrollTop || 0;
    scrollTopRef.current = nextTop;
    S.ws.scrollTop = nextTop;
    anchorRef.current = captureScrollAnchor(flatRows, nextTop, TREE_ROW_HEIGHT, (r) => r.id);
    S.ws.scrollAnchor = anchorRef.current;
    setScrollTop(nextTop);
  };

  const moveSelectionToIndex = (nextIdx) => {
    if (!flatRows.length) return;
    const clamped = Math.max(0, Math.min(flatRows.length - 1, nextIdx));
    const row = flatRows[clamped];
    updateSelected(row.id);
    const nextTop = ensureIndexVisible(clamped, scrollTopRef.current, viewportH, TREE_ROW_HEIGHT);
    const el = scrollRef.current;
    if (el && Math.abs(el.scrollTop - nextTop) > 0.5) el.scrollTop = nextTop;
    scrollTopRef.current = nextTop;
    S.ws.scrollTop = nextTop;
    anchorRef.current = captureScrollAnchor(flatRows, nextTop, TREE_ROW_HEIGHT, (r) => r.id);
    S.ws.scrollAnchor = anchorRef.current;
    setScrollTop(nextTop);
  };

  const onTreeKeyDown = (e) => {
    if (!flatRows.length) return;
    const key = e.key;
    if (key === 'ArrowDown' || key === 'ArrowUp' || key === 'Home' || key === 'End') {
      e.preventDefault();
      const step = stepLinearSelection(flatRows, selectedId, key, (r) => r.id);
      if (step) moveSelectionToIndex(step.index);
      return;
    }
    const curIdx = selectedId ? flatRows.findIndex((r) => r.id === selectedId) : -1;
    const cur = curIdx >= 0 ? flatRows[curIdx] : null;
    if (key === 'Enter' && cur) {
      e.preventDefault();
      if (cur.kind === 'dir') toggleDir(cur.path);
      else openFileViewer(cur.rel);
      return;
    }
    if (key === 'ArrowRight' && cur && cur.kind === 'dir') {
      e.preventDefault();
      if (!cur.isOpen) toggleDir(cur.path);
      else if (curIdx + 1 < flatRows.length && flatRows[curIdx + 1].depth > cur.depth) {
        moveSelectionToIndex(curIdx + 1);
      }
      return;
    }
    if (key === 'ArrowLeft' && cur) {
      e.preventDefault();
      if (cur.kind === 'dir' && cur.isOpen) {
        toggleDir(cur.path);
      } else if (cur.parentPath) {
        const pIdx = flatRows.findIndex((r) => r.id === ('d:' + cur.parentPath));
        if (pIdx >= 0) moveSelectionToIndex(pIdx);
      }
    }
  };

  const win = computeVirtualWindow({
    totalCount: flatRows.length,
    scrollTop,
    viewportHeight: viewportH,
    rowHeight: TREE_ROW_HEIGHT,
    overscan: TREE_OVERSCAN,
  });

  const renderedTreeRows = [];
  for (let i = win.start; i < win.end; i += 1) {
    const row = flatRows[i];
    const isSel = selectedId === row.id;
    const rowSelStyle = isSel
      ? 'outline:1px solid var(--accent);outline-offset:-1px;background:var(--surface-alt);'
      : '';
    if (row.kind === 'dir') {
      renderedTreeRows.push(html`
        <div key=${row.id}
             role="treeitem"
             aria-expanded=${row.isOpen ? 'true' : 'false'}
             aria-selected=${isSel ? 'true' : 'false'}
             data-tree-id=${row.id}
             data-row-index=${i}
             class=${'wsrow ft-dir' + (isSel ? ' sel' : '')}
             style=${'padding-left:' + (6 + row.depth * 12) + 'px;height:' + TREE_ROW_HEIGHT + 'px;min-height:' + TREE_ROW_HEIGHT + 'px;box-sizing:border-box;' + rowSelStyle}
             onClick=${() => toggleDir(row.path)}>
          <span class="ft-caret" aria-hidden="true">${row.isOpen ? '\u25BE' : '\u25B8'}</span>
          <span class="ws-base ft-dirname">${row.name}/</span>
          <span class="muted small-text">${row.count}</span>
        </div>`);
    } else {
      renderedTreeRows.push(html`
        <div key=${row.id}
             role="treeitem"
             aria-selected=${isSel ? 'true' : 'false'}
             data-tree-id=${row.id}
             data-row-index=${i}
             class=${'wsrow ft-file' + (isSel ? ' sel' : '')}
             style=${'padding-left:' + (18 + row.depth * 12) + 'px;height:' + TREE_ROW_HEIGHT + 'px;min-height:' + TREE_ROW_HEIGHT + 'px;box-sizing:border-box;' + rowSelStyle}
             title=${row.rel}
             onClick=${() => updateSelected(row.id)}>
          <button type="button" class="ws-open" title=${PDC.t('gui.files.open_title', null, 'Open in viewer')}
                  onClick=${(e) => { e.stopPropagation(); updateSelected(row.id); openFileViewer(row.rel); }}>
            <span class="ws-base">${row.name}</span>
          </button>
          ${row.indexed ? html`<span class="tag idx" title="in the index">indexed</span>` : null}
          <span class="grow"></span>
          <button type="button" class="ws-at" title=${'Insert @' + row.rel + ' into chat'}
                  onClick=${(e) => { e.stopPropagation(); updateSelected(row.id); insertFileRef(row.rel); }}>@</button>
        </div>`);
    }
  }

  return [
    !S.statusLoaded ? html`<div key="body" class="tip">${PDC.t('gui.opening_workspace', null, 'Opening workspace\u2026')}</div>`
      : !s.root ? html`<div key="body" class="tip">Open a project to browse its files.</div>`
      : S.ws.loading && !all.length ? html`<div key="body" class="tip">Scanning the workspace\u2026</div>`
      : !shown.length ? html`<div key="body" class="tip">${all.length ? 'No file matches the filter.' : 'No files found.'}</div>`
      : [
        html`<div key="ftbar" class="ft-bar" style="flex:none;padding:3px 6px;align-items:center;">
          <button type="button" class="ghost small"
                  title=${PDC.t('gui.files.expand_all', null, 'Expand all folders')}
                  onClick=${expandAll}>\u229E ${PDC.t('gui.files.expand_short', null, 'Expand')}</button>
          <button type="button" class="ghost small"
                  title=${PDC.t('gui.files.collapse_all', null, 'Collapse all folders')}
                  onClick=${collapseAll}>\u229F ${PDC.t('gui.files.collapse_short', null, 'Collapse')}</button>
          ${monorepoPkgs.length ? html`
            <select class="ft-monorepo-select"
                    title=${'Monorepo packages (' + ((monorepo.tools || []).join(', ') || 'workspace') + ')'}
                    value=${flt.endsWith('/') ? flt.slice(0, -1) : ''}
                    onchange=${(e) => {
                      const val = e.target.value;
                      S.ws.filter = val ? (val + '/') : '';
                      emit();
                    }}
                    style="max-width:170px;font-size:11px;">
              <option value="">${'packages (' + PDC.fmtInt(monorepoPkgs.length) + ')'}</option>
              ${monorepoPkgs.map((pkg) => html`
                <option key=${pkg.path} value=${pkg.path}>${pkg.name + ' \u00B7 ' + pkg.path}</option>
              `)}
            </select>` : null}
        </div>`,
        html`<div key="body"
                  ref=${scrollRef}
                  tabIndex="0"
                  role="tree"
                  aria-label="Workspace files"
                  class="ws-list ft-tree"
                  onScroll=${onTreeScroll}
                  onKeyDown=${onTreeKeyDown}>
          <div class="ft-spacer-top" aria-hidden="true"
               style=${'height:' + win.topPad + 'px;flex:none;'}></div>
          ${renderedTreeRows}
          <div class="ft-spacer-bottom" aria-hidden="true"
               style=${'height:' + win.bottomPad + 'px;flex:none;'}></div>
        </div>`,
      ],
    html`<div key="foot" class="muted small-text ws-foot" hidden=${!all.length}>
      ${'Showing ' + PDC.fmtInt(shown.length) + ' of ' + PDC.fmtInt(all.length) + ' files'
        + (monorepoPkgs.length ? ' \u00B7 ' + PDC.fmtInt(monorepoPkgs.length) + ' pkg' : '')
        + (S.ws.truncated ? ' \u00B7 scan capped at ' + PDC.fmtInt(all.length) : '')}
    </div>`,
  ];
}

export {
  FileViewerModalBody,
  WorkspaceFilesView,
  buildTree,
  computeVirtualWindow,
  countTreeFiles,
  flattenVisibleTree,
  openFileViewer,
  reconcileTreeRename,
  renameWorkspaceFile,
};
