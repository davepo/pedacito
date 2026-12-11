// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Review diff drawer, checkpoints/undo and the arena modal.

import { html, render, useCallback, useEffect, useMemo, useRef, useState } from '../vendor.js';
import { PDC, S, add, clear, diffMode, emit, h, job, loadFiles, loadRunnerTargets, refreshState, setPromptDraft, setView } from '../app.js';
import { ArtifactsPane } from './artifacts.js';

function hselOf(rel) {
  const v = S.hsel[rel];
  return Array.isArray(v) ? v : null;
}


function fileHunks(rel) {
  const f = ((S.review && S.review.files) || []).find((x) => x.rel === rel);
  return (f && f.hunks) || [];
}


function toggleHunk(rel, idx, on) {
  const hunks = fileHunks(rel);
  if (!hunks.length) return;
  const cur = hselOf(rel);
  const set = new Set(cur === null ? hunks.map((h) => h.index) : cur);
  if (on) set.add(idx); else set.delete(idx);
  if (set.size === hunks.length) delete S.hsel[rel];
  else S.hsel[rel] = Array.from(set).sort((a, b) => a - b);
  S.sel[rel] = set.size > 0;
  emit();
}


function toggleFileSel(rel, on) {
  S.sel[rel] = on;
  if (on) delete S.hsel[rel]; else S.hsel[rel] = [];
  emit();
}


function reviewCommentsMap(rid) {
  if (!S.ui.reviewComments) S.ui.reviewComments = {};
  const key = String(rid || '');
  if (!S.ui.reviewComments[key]) S.ui.reviewComments[key] = {};
  return S.ui.reviewComments[key];
}

function getHunkComment(rid, rel, hunkIdx) {
  const byFile = reviewCommentsMap(rid)[rel];
  return (byFile && byFile[String(hunkIdx)]) || '';
}

function setHunkComment(rid, rel, hunkIdx, text) {
  const map = reviewCommentsMap(rid);
  if (!map[rel]) map[rel] = {};
  const val = String(text || '');
  if (val.trim()) map[rel][String(hunkIdx)] = val;
  else delete map[rel][String(hunkIdx)];
  emit();
}

function listReviewComments(rid) {
  const map = reviewCommentsMap(rid);
  const out = [];
  Object.keys(map).sort().forEach((rel) => {
    const byHunk = map[rel] || {};
    Object.keys(byHunk).sort((a, b) => Number(a) - Number(b)).forEach((hk) => {
      const txt = String(byHunk[hk] || '').trim();
      if (txt) out.push({ file: rel, hunk: Number(hk), text: txt });
    });
  });
  return out;
}

function requestRevision() {
  if (!S.review || S.ui.reviewBusy) return;
  const comments = listReviewComments(S.review.id);
  if (!comments.length) {
    PDC.toast(PDC.t('gui.diff.need_comment', null, 'Add at least one hunk comment before requesting a revision.'), true);
    return;
  }
  S.ui.reviewBusy = true;
  emit();
  PDC.api('/api/review/request-revision', {
    id: S.review.id,
    comments: comments,
  }).then((j) => {
    S.ui.reviewBusy = false;
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.diff.revision_failed', null, 'Could not request revision.'), true);
      emit();
      return;
    }
    if (S.ui.reviewComments) delete S.ui.reviewComments[String(S.review.id)];
    S.ui.openHunkComment = null;
    S.ui.reviewConflict = '';
    PDC.toast(j.queued
      ? PDC.t('gui.diff.revision_queued', null, 'Revision queued with your review comments.')
      : PDC.t('gui.diff.revision_started', null, 'Revision started with your review comments.'));
    loadReview(true);
    refreshState();
    setView('chat');
  }).catch((err) => {
    S.ui.reviewBusy = false;
    PDC.toast((err && err.message) || PDC.t('gui.diff.revision_failed', null, 'Could not request revision.'), true);
    emit();
  });
}


function loadReview(force) {
  return PDC.api('/api/review').then((j) => {
    const meta = j.review || null;
    const isNew = !!meta && (!S.review || meta.id !== S.review.id);
    const changed = meta ? (!!force || isNew || meta.outcome !== S.review.outcome)
                         : !!S.review;
    S.review = meta;
    if (!meta) { S.diff = null; S.editing = false; S.ui.reviewConflict = ''; emit(); return; }
    if (!changed) { emit(); return; }
    S.editing = false;
    S.editAfterLoad = false;
    if (isNew || meta.outcome) {
      S.sel = {};
      S.hsel = {};
      S.ui.reviewConflict = '';
      meta.files.forEach((f) => { S.sel[f.rel] = true; });
    } else {
      // Preserve checked files and valid hunk selections across transient re-renders/reloads.
      const nextSel = {};
      const nextHsel = {};
      meta.files.forEach((f) => {
        nextSel[f.rel] = (f.rel in S.sel) ? S.sel[f.rel] : true;
        if (Array.isArray(S.hsel[f.rel])) {
          const valid = new Set((f.hunks || []).map((hk) => hk.index));
          const kept = S.hsel[f.rel].filter((idx) => valid.has(idx));
          if (kept.length && kept.length < valid.size) nextHsel[f.rel] = kept;
        }
      });
      S.sel = nextSel;
      S.hsel = nextHsel;
    }
    S.ui.folds = {};
    const fresh = !meta.files.some((f) => f.rel === S.diffRel);
    if (fresh) S.diffRel = ((meta.files.filter((f) => !f.source)[0] || meta.files[0] || {}).rel) || '';
    if (meta.pending && (isNew || fresh)) {
      S.ui.diffOpen = true;               // stage it, expand it: chat beside it
      if (isNew) PDC.toast('Staged review \u2014 '
        + meta.files.filter((f) => !f.source).length + ' file(s) awaiting your decision.');
    }
    if (S.diffRel) loadDiffFile(S.diffRel); else { S.diff = null; emit(); }
  });
}


function loadDiffFile(rel) {
  if (!S.review) return;
  S.diffRel = rel; S.diff = null; S.ui.folds = {};
  emit();
  PDC.api('/api/review/file?id=' + S.review.id + '&rel=' + encodeURIComponent(rel)).then((d) => {
    S.diff = d._status === 200 ? d : null;
    if (S.editAfterLoad) {                // the \u270E on a file-strip row
      S.editAfterLoad = false;
      S.editing = !!S.diff;
    }
    emit();
  });
}


function reloadReview() {
  if (!S.review || S.ui.reviewBusy) return;
  S.ui.reviewBusy = true;
  emit();
  PDC.api('/api/review/reload', { id: S.review.id }).then((j) => {
    S.ui.reviewBusy = false;
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.diff.reload_failed', null, 'Could not reload review from disk.'), true);
      emit();
      return;
    }
    S.ui.reviewConflict = '';
    const count = (j.reloaded_files || []).length;
    PDC.toast(count
      ? PDC.t('gui.diff.reloaded_n', { n: count }, 'Re-diffed ' + count + ' modified file(s) against disk.')
      : PDC.t('gui.diff.reloaded', null, 'Review refreshed against current disk state.'));
    loadReview(true);
    refreshState();
  }).catch((err) => {
    S.ui.reviewBusy = false;
    PDC.toast((err && err.message) || PDC.t('gui.diff.reload_failed', null, 'Could not reload review from disk.'), true);
    emit();
  });
}


function decide(action) {
  if (!S.review || S.ui.reviewBusy) return;
  if (S.editing) { PDC.toast('Click "\u2716 Show diff" to keep your edit first.', true); return; }
  let files = null, acceptedHunks = null;
  if (S.review.partial_ok) {
    files = [];
    const partial = {};
    S.review.files.forEach((f) => {
      if (f.source || S.sel[f.rel] === false) return;
      const hunks = f.hunks || [];
      const sel = hselOf(f.rel);
      if (sel === null || !hunks.length || sel.length === hunks.length) {
        files.push(f.rel);
      } else if (sel.length > 0) {
        files.push(f.rel);
        partial[f.rel] = sel;
      }
    });
    if (Object.keys(partial).length) acceptedHunks = partial;
  }
  S.ui.reviewBusy = true;
  emit();
  PDC.api('/api/review/decide', { id: S.review.id, action: action, files: files,
                                  accepted_hunks: acceptedHunks }).then((j) => {
    S.ui.reviewBusy = false;
    if (j.ok) {
      S.ui.reviewConflict = '';
      PDC.toast(action === 'apply' ? j.detail || 'Changes written.' : 'Rejected. No files were changed.');
    } else {
      const detail = j.detail || 'failed';
      const isConflict = !!j.conflict || /changed on disk|was created by something else|\(deleted\)/i.test(detail);
      if (isConflict) {
        S.ui.reviewConflict = detail;
        S.ui.diffOpen = true;
      }
      PDC.toast(detail, true);
    }
    loadReview(); refreshState();
  }).catch((err) => {
    S.ui.reviewBusy = false;
    PDC.toast((err && err.message) || 'failed', true);
    loadReview(); refreshState();
  });
}


const editBox = { current: null };


function toggleEdit() {
  if (!S.review || !S.diff) return;
  if (!S.editing) { S.editing = true; emit(); return; }
  const text = editBox.current ? editBox.current.value : S.diff.after;
  PDC.api('/api/review/rediff', { id: S.review.id, rel: S.diffRel, text: text }).then((d) => {
    S.editing = false;
    if (d._status === 200) {
      S.diff = d;
      // A hand edit re-segments the file: refresh hunks, drop any stale
      // hunk selection (it referred to the old segmentation).
      delete S.hsel[S.diffRel];
      S.review.files.forEach((f) => { if (f.rel === S.diffRel) { f.added = d.added; f.removed = d.removed; f.edited = true; f.hunks = d.hunks || []; } });
    } else PDC.toast(d.detail || 'could not update', true);
    emit();
  });
}


function cpTime(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? String(ts) : d.toLocaleString();
}


function fetchCheckpoints() {
  if (!S.status.root) {
    S.cp = { items: [], head_id: '', external_pending: [], loaded: true };
    emit();
    return Promise.resolve({ ok: true, checkpoints: [], head_id: '', external_pending: [] });
  }
  return PDC.api('/api/checkpoints').then((j) => {
    if (j._status === 200 && j.ok) {
      S.cp.items = j.checkpoints || [];
      S.cp.head_id = j.head_id || '';
      S.cp.external_pending = j.external_pending || [];
      S.cp.loaded = true;
      emit();
    }
    return j;
  }, () => ({ ok: false, checkpoints: [], head_id: '', external_pending: [] }));
}


function loadCheckpoints(force) {
  if (force || !S.cp.loaded) return fetchCheckpoints();
  return Promise.resolve({ ok: true, checkpoints: S.cp.items, head_id: S.cp.head_id, external_pending: S.cp.external_pending || [] });
}


function restoreCheckpoint(id, files) {
  return PDC.api('/api/checkpoints/restore', { id: id, files: files || null })
    .then((j) => {
      if (j.ok) {
        PDC.toast(j.detail || 'Restored.');
        refreshState(); loadFiles(true); loadRunnerTargets(true);
        loadCheckpoints(true);
      } else PDC.toast(j.detail || 'Restore failed.', true);
      return j;
    }, () => ({ ok: false, detail: 'Restore failed.' }));
}


function branchFromCheckpoint(cp, onBranched) {
  PDC.confirm('Branch from ' + cp.id + '?\n\nThe workspace is restored to '
    + 'that checkpoint and the next prompt branches a new run from there. '
    + 'Your current files are saved in a safety checkpoint first.', 'Branch', true)
    .then((ok) => {
      if (!ok) return;
      restoreCheckpoint(cp.id, null).then((j) => {
        if (!j.ok) return;
        if (typeof onBranched === 'function') onBranched();
        setPromptDraft('Branch from checkpoint ' + cp.id + ' (' + (cp.label || '') + '): ', 'task');
        PDC.toast('Workspace restored \u2014 type the new prompt.');
      });
    });
}


function openGitDialog() {
  const body = h('div', { class: 'git-dialog' });
  const msg = h('textarea', {
    class: 'grow cp-name',
    rows: 3,
    placeholder: 'Commit message (a Conventional Commit subject is a good fit)',
    style: 'width:100%;min-height:64px;font-family:var(--mono,monospace)',
  });
  const branchName = h('input', {
    type: 'text', class: 'grow cp-name',
    placeholder: 'new branch name (letters, digits, . _ / -)',
  });
  const stageAll = h('input', { type: 'checkbox' });
  const banner = h('div', { class: 'note-box err', style: 'display:none' });
  let status = null;
  let busy = false;

  const showBanner = (findings) => {
    const list = Array.isArray(findings) ? findings : [];
    if (!list.length) {
      banner.style.display = 'none';
      banner.textContent = '';
      return;
    }
    banner.style.display = '';
    banner.textContent = '\u26A0 Secret pre-flight: ' + list.length
      + ' possible credential(s) in the staged diff ('
      + list.slice(0, 3).map((f) => f.kind + ' ' + f.file + ':' + f.line).join(', ')
      + '). Remove them before committing \u2014 commit anyway only if you are sure.';
  };

  const apply = (j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || 'Git command failed.', true);
      return false;
    }
    status = j;
    showBanner(j.findings);
    render();
    return true;
  };

  const reload = () => PDC.api('/api/git/status').then(apply,
    () => {
      clear(body);
      body.appendChild(h('div', { class: 'note-box err',
        text: 'Could not read git status for this project.' }));
    });

  const post = (path, payload, clearMessage) => {
    if (busy) return;
    busy = true;
    PDC.api(path, payload).then((j) => {
      busy = false;
      if (clearMessage && j && j.ok) msg.value = '';
      apply(j);
    }, () => {
      busy = false;
      PDC.toast('Git command failed.', true);
    });
  };

  const doCommit = (allowSecrets) => {
    if (busy) return;
    const message = String(msg.value || '').trim();
    busy = true;
    PDC.api('/api/git/commit', {
      message: message,
      allow_secrets: !!allowSecrets,
      stage_all: !!stageAll.checked,
    }).then((j) => {
      busy = false;
      if (j && j.ok) {
        msg.value = '';
        PDC.toast('Committed ' + String(j.commit || '').slice(0, 12) + ' \u2014 nothing was pushed.');
        apply(j);
        return;
      }
      const detail = String((j && j.detail) || 'Commit failed.');
      if (!allowSecrets && /secret/i.test(detail)) {
        PDC.confirm(detail + '\n\nCommit anyway? This records the finding in '
          + 'git history.', 'Commit anyway', true).then((ok) => {
          if (ok) doCommit(true);
        });
        return;
      }
      PDC.toast(detail, true);
    }, () => {
      busy = false;
      PDC.toast('Commit failed.', true);
    });
  };

  const draft = () => {
    if (busy) return;
    busy = true;
    PDC.api('/api/git/commit', { draft_only: true }).then((j) => {
      busy = false;
      if (!j || !j.ok) {
        PDC.toast((j && j.detail) || 'Could not draft a commit message.', true);
        return;
      }
      msg.value = j.message || '';
      showBanner(j.findings);
      PDC.toast('Draft message ready \u2014 review it before committing.');
    }, () => {
      busy = false;
      PDC.toast('Could not draft a commit message.', true);
    });
  };

  const fileRow = (kind, path, action, label) => {
    const row = h('div', { class: 'cp-file', title: path },
      h('span', { class: 'cp-status ' + kind, text: kind }),
      h('span', { class: 'cp-path mono ellip', text: path }));
    if (action) {
      row.appendChild(h('button', {
        class: 'small', text: label,
        onclick: () => post(action, { paths: [path] }, false),
      }));
    }
    return row;
  };

  function render() {
    clear(body);
    if (!status) {
      body.appendChild(h('div', { class: 'tip', text: 'Loading git status\u2026' }));
      return;
    }
    body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' },
      h('b', { text: 'Branch: ' + (status.branch || '(detached)') }),
      h('span', { class: 'muted small-text',
        text: status.dirty ? 'uncommitted changes' : 'clean' }),
      h('button', { class: 'small', text: '\u21BB', title: 'reload git status',
        onclick: reload })));
    body.appendChild(banner);
    showBanner(status.findings);

    const staged = status.staged || [];
    const unstaged = status.unstaged || [];
    const untracked = status.untracked || [];
    const conflicts = status.conflicts || [];
    const groups = [
      ['staged', staged, '/api/git/unstage', 'Unstage'],
      ['unstaged', unstaged, '/api/git/stage', 'Stage'],
      ['untracked', untracked, '/api/git/stage', 'Stage'],
    ];
    let shown = 0;
    groups.forEach(([kind, paths, path, label]) => {
      if (!paths.length) return;
      shown += 1;
      body.appendChild(h('div', { class: 'small-text muted',
        style: 'margin:8px 0 3px', text: kind + ' (' + paths.length + ')' }));
      const list = h('div', { class: 'cp-list' });
      paths.forEach((p) => list.appendChild(fileRow(kind, p, path, label)));
      body.appendChild(list);
    });
    if (conflicts.length) {
      shown += 1;
      body.appendChild(h('div', { class: 'note-box err',
        text: 'Merge conflicts: ' + conflicts.join(', ') }));
    }
    if (!shown) {
      body.appendChild(h('div', { class: 'tip',
        text: 'No staged, unstaged or untracked changes.' }));
    }

    const commitBox = h('div', { style: 'margin-top:12px' });
    commitBox.appendChild(h('div', { class: 'small-text muted',
      text: 'Commit message (scan runs again before the commit)' }));
    commitBox.appendChild(msg);
    const tools = h('div', { class: 'row', style: 'margin-top:6px' },
      h('label', { class: 'chk' }, stageAll, 'stage all'),
      h('button', { class: 'small', text: 'Draft message', onclick: draft }),
      h('button', { class: 'small primary', text: PDC.picardText('Commit'),
        title: PDC.picardTitle('Commit') || null,
        onclick: () => doCommit(false) }));
    commitBox.appendChild(tools);
    body.appendChild(commitBox);

    const branchBox = h('div', { class: 'cp-tools', style: 'margin-top:10px' },
      branchName,
      h('button', { class: 'small', text: '+ Branch', onclick: () => {
        const name = String(branchName.value || '').trim();
        if (!name) { PDC.toast('Name the branch first.', true); return; }
        post('/api/git/branch', { name: name, checkout: true }, false);
        branchName.value = '';
      } }));
    body.appendChild(branchBox);
    body.appendChild(h('div', { class: 'tip', style: 'margin-top:10px',
      text: 'Pull requests: `pedacito pr` drafts from the branch diff and opens '
        + 'it with gh. Pedacito never pushes for you.' }));
  }

  render();
  reload();
  PDC.modal('Git \u2014 commit & pull request', body,
    [{ label: 'Close' }], { wide: true });
}


function openCheckpointsDialog() {
  const body = h('div', { class: 'cp-dialog' });
  let selected = S.cp.head_id || '';
  let against = 'parent';
  let diff = null;
  let cpModal = null;

  const loadDiff = () => {
    if (!selected) { diff = null; renderBody(); return; }
    diff = null;
    renderBody();
    PDC.api('/api/checkpoints/diff?id=' + encodeURIComponent(selected)
      + '&against=' + against).then((j) => {
      if (j._status !== 200) {
        diff = null;
        renderBody();
        return;
      }
      diff = j;
      renderBody();
    });
  };
  function pick(cp) {
    selected = cp.id;
    loadDiff();
  }
  function renderExternalPreview(extList) {
    if (!extList || !extList.length) return;
    const box = h('div', { class: 'note-box small-text', style: 'margin-top:6px' });
    box.appendChild(h('b', {
      text: PDC.t('gui.cp.external_pending', { n: extList.length },
        'Pending external-file backups (' + extList.length + ' will be reverted on Restore):')
    }));
    extList.forEach((ex) => {
      box.appendChild(h('div', { class: 'mono', style: 'margin-top:2px',
        text: (ex.action === 'delete' ? '[remove created] ' : '[restore preimage] ') + (ex.target_path || '') }));
    });
    body.appendChild(box);
  }
  function renderBody() {
    clear(body);
    const cp = S.cp.items.find((c) => c.id === selected) || null;
    const extPending = (diff && diff.external_pending) || S.cp.external_pending || [];
    const name = h('input', { type: 'text', class: 'grow cp-name',
      placeholder: 'name this checkpoint (e.g. before refactor)' });
    body.appendChild(h('div', { class: 'cp-tools' },
      name,
      h('button', { class: 'small primary', text: '+ Checkpoint', onclick: () => {
        const label = String(name.value || '').trim();
        if (!label) { PDC.toast('Name the checkpoint first.', true); return; }
        PDC.api('/api/checkpoints/create', { label: label }).then((j) => {
          PDC.toast(j.ok ? 'Checkpoint ' + j.checkpoint.id + ' recorded.'
            : (j.detail || 'Could not create the checkpoint.'), !j.ok);
          if (j.ok) { selected = j.checkpoint.id; fetchCheckpoints().then(loadDiff); }
        });
      } }),
      h('button', { class: 'small', text: '\u21BB', title: 'reload the tree',
        onclick: () => fetchCheckpoints().then(loadDiff) })));
    if (!S.cp.items.length) {
      body.appendChild(h('div', { class: 'tip', text: 'No checkpoints yet. '
        + 'One is recorded automatically after every Task, Auto step and New '
        + 'scaffold, or make one above.' }));
      if (extPending.length) {
        renderExternalPreview(extPending);
        body.appendChild(h('div', { class: 'cp-actions' },
          h('button', { class: 'small danger', text: '\u21BA Revert Pending External Writes',
            onclick: () => {
              PDC.confirm('Revert ' + extPending.length + ' pending external file write(s)?', 'Revert', true)
                .then((ok) => { if (ok) restoreCheckpoint('__external__', null).then(renderBody); });
            } })));
      }
      return;
    }
    if (!selected || !S.cp.items.some((c) => c.id === selected)) {
      selected = S.cp.head_id || S.cp.items[S.cp.items.length - 1].id;
    }
    const list = h('div', { class: 'cp-list' });
    S.cp.items.forEach((item) => {
      const node = h('button', {
        class: 'cp-node' + (item.id === selected ? ' on' : ''),
        title: item.id,
        onclick: () => pick(item),
      });
      node.appendChild(h('span', { class: 'cp-mark', text: item.head ? '\u25CF' : (item.parent_id ? '\u25CB' : '\u25C7') }));
      node.appendChild(h('span', { class: 'cp-id mono', text: item.id }));
      node.appendChild(h('span', { class: 'tag', text: item.mode || 'task' }));
      node.appendChild(h('span', { class: 'cp-label ellip', text: item.label || '(untitled)' }));
      node.appendChild(h('span', { class: 'muted small-text cp-meta',
        text: (item.files_changed || []).length + ' file(s) \u00B7 ' + cpTime(item.timestamp) }));
      if (item.parent_id) {
        node.appendChild(h('span', { class: 'cp-parent muted small-text',
          text: '\u21B3 ' + item.parent_id }));
      }
      list.appendChild(node);
    });
    body.appendChild(list);
    if (!cp) return;
    body.appendChild(h('div', { class: 'cp-actions' },
      h('button', { class: 'small', text: against === 'parent'
          ? 'Base: parent \u21C4' : 'Base: workspace \u21C4',
        title: 'toggle the diff base',
        onclick: () => { against = against === 'parent' ? 'workspace' : 'parent'; diff = null; loadDiff(); } }),
      h('button', { class: 'small danger', text: '\u21BA Restore Entire Workspace',
        onclick: () => {
          const extNote = extPending.length
            ? ('\n\nAlso reverts ' + extPending.length + ' pending external file write(s).')
            : '';
          PDC.confirm('Restore the whole workspace to ' + cp.id + '?\n\n'
            + 'Dirty changes are saved in a safety checkpoint first. Files '
            + 'created after that checkpoint are removed.' + extNote, 'Restore', true)
            .then((ok) => { if (ok) restoreCheckpoint(cp.id, null).then(loadDiff); });
        } }),
      h('button', { class: 'small primary', text: '\u2442 Branch Prompt From Here',
        onclick: () => branchFromCheckpoint(cp, () => { if (cpModal) cpModal.close(); }) })));
    renderExternalPreview(extPending);
    if (!diff) {
      body.appendChild(h('div', { class: 'tip', text: 'Loading diff\u2026' }));
      return;
    }
    const files = h('div', { class: 'cp-files' });
    const pre = h('pre', { class: 'cp-diff' });
    const showFile = (f) => {
      Array.from(files.children).forEach((row) => row.classList.remove('on'));
      if (f && f.row) f.row.classList.add('on');
      pre.textContent = f ? (f.diff || '(binary file or no textual diff)')
        : (diff.diff || 'No differences against ' + against + '.');
    };
    files.appendChild(h('button', { class: 'cp-file-all small', text: 'All files ('
      + (diff.changed_files || []).length + ')', onclick: () => showFile(null) }));
    (diff.files || []).forEach((f) => {
      const row = h('div', { class: 'cp-file' + (f.status === 'deleted' ? ' gone' : ''),
        title: f.path, onclick: () => showFile(f) });
      f.row = row;
      row.appendChild(h('span', { class: 'cp-status ' + f.status, text: f.status }));
      row.appendChild(h('span', { class: 'cp-path mono ellip', text: f.path }));
      row.appendChild(h('span', { class: 'muted small-text',
        text: '+' + (f.added || 0) + ' / -' + (f.removed || 0) }));
      row.appendChild(h('button', { class: 'small', text: 'Restore Selected File',
        onclick: (e) => {
          e.stopPropagation();
          PDC.confirm('Restore only \u201c' + f.path + '\u201d from ' + cp.id + '?',
            'Restore file', true).then((ok) => {
              if (ok) restoreCheckpoint(cp.id, [f.path]).then(loadDiff);
            });
        } }));
      files.appendChild(row);
    });
    pre.textContent = diff.diff || 'No differences against ' + against + '.';
    body.appendChild(files);
    body.appendChild(pre);
  }

  S.cp.head_id = S.cp.head_id || '';
  fetchCheckpoints().then(() => {
    selected = selected || S.cp.head_id
      || (S.cp.items.length ? S.cp.items[S.cp.items.length - 1].id : '');
    loadDiff();
  });
  cpModal = PDC.modal('Checkpoints / Undo', body,
    [{ label: 'Close' }], { wide: true });
}


function openArena() {
  const st = { jobId: 0, timer: 0, running: false, initialId: '', state: null };
  const selA = h('select', { id: 'arenaA' });
  const selB = h('select', { id: 'arenaB' });
  const promptIn = h('textarea', { rows: 3, spellcheck: false,
    placeholder: 'the task both contestants should run, e.g. add a --json flag to the CLI' });
  const statusLine = h('div', { class: 'bench-status' });
  const resultBox = h('div', { class: 'bench-result' });
  const runBtn = h('button', { class: 'primary', text: 'Run Arena' });

  const fillProfiles = () => {
    const s = S.status || {};
    const names = s.profiles || [];
    const models = s.profile_models || {};
    [selA, selB].forEach((sel, i) => {
      clear(sel);
      sel.appendChild(h('option', { value: '',
        text: '(active' + (s.profile ? ': ' + s.profile : '') + ')' }));
      names.forEach((n) => sel.appendChild(h('option', { value: n,
        text: n + (models[n] ? ' \u00b7 ' + models[n] : '') })));
      if (names.length > i) sel.value = names[i];
    });
  };
  const spec = (sel) => sel.value || (S.status.profile || S.status.model || '');
  const metric = (grid, label, value) => {
    grid.appendChild(h('div', { class: 'bench-metric' },
      h('span', { class: 'muted small-text', text: label }),
      h('b', { text: value })));
  };
  const applyWinner = (side) => {
    const state = st.state;
    if (!state || state.winner) return;
    PDC.api('/api/arena/apply', { arena_id: state.arena_id, winner: side }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not apply the winner', true); return; }
      state.winner = side;
      PDC.toast('Arena winner applied: ' + (j.model || side.toUpperCase())
        + ' (' + (j.files_changed || []).length + ' file(s)). Undo via Checkpoints.');
      scorecard(state);
      PDC.refreshState();
    });
  };
  const sideBox = (state, side) => {
    const rec = (state.contestants || {})[side] || {};
    const ok = !!rec.ok;
    const won = state.winner === side;
    const box = h('div', { class: 'bench-score arena-side ' + (ok ? 'ok' : 'bad') + (won ? ' won' : '') });
    box.appendChild(h('div', { class: 'bench-score-head' },
      h('span', { class: 'bench-big', text: side.toUpperCase() }),
      h('b', { text: (rec.provider ? rec.provider + ' / ' : '') + (rec.model || '?') }),
      h('span', { class: 'tag ' + (ok ? 'ok' : ''), text: ok ? 'EDITS LANDED' : 'NO EDITS' }),
      won ? h('span', { class: 'tag ok', text: 'WINNER APPLIED' }) : null));
    const grid = h('div', { class: 'bench-grid' });
    metric(grid, 'Files changed', String((rec.files_changed || []).length));
    metric(grid, 'Duration', Number(rec.elapsed_sec || 0).toFixed(1) + 's');
    metric(grid, 'Speed', Number(rec.tok_per_sec || 0).toFixed(1) + ' tok/s');
    metric(grid, 'Tokens', PDC.fmtInt(rec.total_tokens || 0));
    box.appendChild(grid);
    if (rec.summary) {
      box.appendChild(h('div', { class: 'muted small-text arena-summary', text: rec.summary }));
    }
    const files = rec.files_changed || [];
    if (files.length) {
      box.appendChild(h('div', { class: 'bench-label', text: 'Changed files' }));
      box.appendChild(h('div', { class: 'mono small-text arena-files', text: files.join('\n') }));
    }
    box.appendChild(h('div', { class: 'bench-label', text: 'Diff' }));
    const pre = h('pre', { class: 'cp-diff arena-diff' });
    pre.textContent = rec.diff || '(no file changes)';
    box.appendChild(pre);
    if (!state.winner) {
      box.appendChild(h('div', { class: 'bench-actions' },
        h('button', { class: 'primary', text: 'Apply ' + side.toUpperCase() + '\u2019s changes',
          onclick: () => applyWinner(side) })));
    }
    return box;
  };
  const scorecard = (state) => {
    clear(resultBox);
    st.state = state;
    if (!state) return;
    resultBox.appendChild(h('div', { class: 'muted small-text',
      text: 'Arena ' + state.arena_id + ' \u00b7 ' + (state.prompt || '') }));
    resultBox.appendChild(h('div', { class: 'arena-grid' },
      sideBox(state, 'a'), sideBox(state, 'b')));
  };
  const finish = (state) => {
    st.running = false;
    st.jobId = 0;
    runBtn.disabled = false;
    runBtn.textContent = 'Run Arena';
    statusLine.textContent = 'Finished. Compare the two runs, then apply a winner.';
    scorecard(state);
  };
  const poll = () => {
    clearTimeout(st.timer);
    PDC.api('/api/arena/last').then((j) => {
      const state = j.ok ? j.arena : null;
      if (state && state.arena_id && state.arena_id !== st.initialId) { finish(state); return; }
      if (!st.jobId) return;
      const job = S.status.job;
      if (!job || job.id !== st.jobId) {
        // The job slot freed: one last read covers the save-then-end race.
        if (state && state.arena_id && state.arena_id !== st.initialId) { finish(state); return; }
        st.running = false;
        runBtn.disabled = false;
        runBtn.textContent = 'Run Arena';
        statusLine.textContent = 'The arena job ended without a result; see Activity/Chat for the error.';
        return;
      }
      statusLine.textContent = 'Running\u2026 both contestants work in isolated sandboxes. Watch Activity for live progress.';
      st.timer = setTimeout(poll, 1500);
    }).catch(() => { st.timer = setTimeout(poll, 2500); });
  };
  const run = () => {
    if (st.running) return;
    const text = promptIn.value.trim();
    if (!text) { PDC.toast('Describe the task both contestants should run.', true); return; }
    const a = spec(selA), b = spec(selB);
    if (!a || !b) { PDC.toast('Pick two contestants.', true); return; }
    if (S.status.job) { PDC.toast('Another job is running. Wait for it or press Stop.', true); return; }
    st.running = true;
    st.initialId = (st.state || {}).arena_id || '';
    runBtn.disabled = true;
    runBtn.textContent = 'Running\u2026';
    clear(resultBox);
    statusLine.textContent = 'Starting\u2026';
    PDC.api('/api/arena/run', { text: text, model_a: a, model_b: b }).then((j) => {
      if (!j.ok) {
        st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Arena';
        statusLine.textContent = j.detail || 'Could not start the arena.';
        PDC.toast(j.detail || 'arena did not start', true);
        return;
      }
      st.jobId = j.job;
      statusLine.textContent = 'Running\u2026 watch Activity for live progress.';
      poll();
    }).catch((e) => {
      st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Arena';
      statusLine.textContent = 'Could not start the arena: ' + e;
    });
  };
  runBtn.addEventListener('click', run);

  const body = h('div', { class: 'bench-wrap' },
    h('div', { class: 'bench-intro' },
      h('h4', { text: 'Run one prompt on two models, side by side' }),
      h('div', { class: 'muted small-text', text: 'Each contestant works in an isolated sandbox copy of the workspace \u2014 the real project stays untouched until you apply a winner (checkpointed, undoable).' })),
    h('div', { class: 'bench-form' },
      h('label', { class: 'bench-field' }, h('span', { text: 'Contestant A' }), selA),
      h('label', { class: 'bench-field' }, h('span', { text: 'Contestant B' }), selB)),
    h('label', { class: 'bench-field' }, h('span', { text: 'Task prompt' }), promptIn),
    h('div', { class: 'row gap bench-runrow' }, runBtn, statusLine),
    resultBox);
  PDC.modal('Model Arena (A/B)', body, [{ label: 'Close' }],
    { wide: true, onClose: () => clearTimeout(st.timer) });
  fillProfiles();
  PDC.api('/api/arena/last').then((j) => {
    if (j.ok && j.arena) {
      st.initialId = j.arena.arena_id || '';
      scorecard(j.arena);
      statusLine.textContent = 'Last arena shown. Run a new one above.';
    }
  }).catch(() => {});
}


function setDiffMode(m) {
  S.ui.diffMode = m;
  try { localStorage.setItem('pedacito_diff_mode', m); } catch (e) {}
  emit();
}


function markedCells(text, spans) {
  if (!spans || !spans.length) return [text];
  const out = [];
  let pos = 0;
  spans.forEach((s, i) => {
    if (s[0] > pos) out.push(text.slice(pos, s[0]));
    out.push(html`<mark key=${i}>${text.slice(s[0], s[1])}</mark>`);
    pos = s[1];
  });
  if (pos < text.length) out.push(text.slice(pos));
  return out;
}


function codeLine(kind, no, cells, show, key) {
  return html`<div key=${key} class=${'l ' + kind} hidden=${!show}>
    <span class="n">${no == null ? '' : String(no)}</span>
    <span class="t">${cells}</span>
  </div>`;
}


function uniLine(kind, no, cells, show, key) {   // unified row with +/\u2212 mark
  const pm = kind === 'add' ? '+' : (kind === 'del' ? '\u2212' : '\u00A0');
  return html`<div key=${key} class=${'l u ' + kind} hidden=${!show}>
    <span class="n">${no == null ? '' : String(no)}</span>
    <span class="pm">${pm}</span>
    <span class="t">${cells}</span>
  </div>`;
}


function setReviewTab(tab) {
  S.ui.reviewTab = tab;
  emit();
}

function ReviewPane() {
  const tab = S.ui.reviewTab === 'artifacts' ? 'artifacts' : 'diff';
  return html`
    <div class="review-pane">
      <div class="review-tabs" role="tablist">
        <button role="tab" class=${'small' + (tab === 'diff' ? ' on' : '')}
                aria-selected=${tab === 'diff' ? 'true' : 'false'}
                onClick=${() => setReviewTab('diff')}>${PDC.t('gui.review.tab_diff', null, 'Diff')}</button>
        <button role="tab" class=${'small' + (tab === 'artifacts' ? ' on' : '')}
                aria-selected=${tab === 'artifacts' ? 'true' : 'false'}
                onClick=${() => setReviewTab('artifacts')}>${PDC.t('gui.review.tab_artifacts', null, 'Artifacts')}</button>
      </div>
      ${tab === 'artifacts' ? html`<${ArtifactsPane} />` : html`<${DiffPane} />`}
    </div>`;
}

function DiffPane() {
  const R = S.review, D = S.diff;
  const unified = S.ui.diffMode === 'unified';
  const oldRef = useRef(null), newRef = useRef(null);
  const [editDraft, setEditDraft] = useState('');
  useEffect(() => {                       // keep the two panes in step
    const a = oldRef.current, b = newRef.current;
    if (!a || !b) return;
    const sa = () => { if (b.scrollTop !== a.scrollTop) b.scrollTop = a.scrollTop; };
    const sb = () => { if (a.scrollTop !== b.scrollTop) a.scrollTop = b.scrollTop; };
    a.addEventListener('scroll', sa); b.addEventListener('scroll', sb);
    return () => { a.removeEventListener('scroll', sa); b.removeEventListener('scroll', sb); };
  }, [D, S.diffRel, S.editing]);
  useEffect(() => {                       // fill the editor when entering it
    if (S.editing) {
      const next = (D && D.after) || '';
      setEditDraft(next);
      if (editBox.current) editBox.current.value = next;
    }
  }, [S.editing, D]);
  useEffect(() => {                       // keep textarea synced across split/unified toggle
    if (S.editing && editBox.current && editBox.current.value !== editDraft) {
      editBox.current.value = editDraft;
    }
  }, [unified, S.editing]);
  useEffect(() => {
    if (!S.editing) return undefined;
    const onBeforeUnload = (e) => {
      const cur = editBox.current ? editBox.current.value : editDraft;
      if (D && cur !== (D.after || '')) {
        e.preventDefault();
        e.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [S.editing, D, editDraft]);
  const switchDiffFile = useCallback((rel, editAfter) => {
    if (!R) return;
    if (rel === S.diffRel) {
      if (editAfter && !S.editing && S.diff) toggleEdit();
      return;
    }
    if (!S.editing) {
      S.editAfterLoad = !!editAfter;
      loadDiffFile(rel);
      return;
    }
    const currentText = editBox.current ? editBox.current.value : editDraft;
    const dirty = D && currentText !== (D.after || '');
    if (!dirty) {
      S.editing = false;
      S.editAfterLoad = !!editAfter;
      loadDiffFile(rel);
      return;
    }
    const fromRel = S.diffRel;
    PDC.modal('Unsaved changes',
      h('p', { style: 'margin:0', text: 'Save your edits to ' + fromRel + ' before switching to ' + rel + '?' }),
      [
        { label: 'Cancel' },
        { label: 'Discard', danger: true, onclick: () => {
          S.editing = false;
          S.editAfterLoad = !!editAfter;
          loadDiffFile(rel);
        } },
        { label: 'Save & switch', primary: true, onclick: () => {
          PDC.api('/api/review/rediff', { id: R.id, rel: fromRel, text: currentText }).then((d) => {
            S.editing = false;
            if (d._status === 200) {
              const item = (S.review && S.review.files || []).find((x) => x.rel === fromRel);
              if (item) { item.added = d.added; item.removed = d.removed; item.edited = true; item.hunks = d.hunks || []; }
              delete S.hsel[fromRel];   // re-segmented: old hunk choices are stale
              S.editAfterLoad = !!editAfter;
              loadDiffFile(rel);
            } else {
              PDC.toast(d.detail || 'could not update', true);
              emit();
            }
          });
        } },
      ], { narrow: true });
  }, [R, D, editDraft]);
  useEffect(() => {
    if (!R || !R.files || R.files.length < 2) return;
    const onKey = (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key !== '[' && e.key !== ']') return;
      const t = e.target;
      const tag = (t && t.tagName || '').toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable)) return;
      if (document.querySelector('.overlay') || !S.ui.diffOpen) return;
      const idx = R.files.findIndex((f) => f.rel === S.diffRel);
      const len = R.files.length;
      const next = idx < 0 ? 0 : (idx + (e.key === ']' ? 1 : -1) + len) % len;
      e.preventDefault();
      switchDiffFile(R.files[next].rel, false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [R, S.diffRel, S.ui.diffOpen, switchDiffFile]);
  const foldSig = Object.keys(S.ui.folds).filter((k) => k.startsWith(S.diffRel + '#')).join('|');
  const pending = !!(R && R.pending);
  const canSelect = !!(pending && R.partial_ok);
  const hselSig = JSON.stringify(pending ? hselOf(S.diffRel) : (R && R.accepted_hunks && R.accepted_hunks[S.diffRel]));
  const openHC = S.ui.openHunkComment || null;
  const fileComments = (R && reviewCommentsMap(R.id)[S.diffRel]) || {};
  const commentSig = JSON.stringify([openHC, fileComments]);
  const allComments = R ? listReviewComments(R.id) : [];
  const { oldRows, newRows, uniRows } = useMemo(() => {
    const oldR = [], newR = [], uniR = [];
    const rows = (D && D.rows) || [];
    const hunks = (D && D.hunks) || [];
    const hsel = pending ? hselOf(S.diffRel) : (() => {
      const f = (R && R.files || []).find((x) => x.rel === S.diffRel);
      if (f && Array.isArray(f.accepted_hunks)) return f.accepted_hunks;
      const ah = (R && R.accepted_hunks) || {};
      return Array.isArray(ah[S.diffRel]) ? ah[S.diffRel] : null;
    })();
    let lastHunk = -1;
    rows.forEach((r, i) => {
      const key = 'r' + i;
      if (r[0] === 'skip') {
        const foldKey = S.diffRel + '#' + r[2];
        const opened = S.ui.folds[foldKey] === true;
        const label = '\u22EF ' + r[1] + ' unchanged line' + (r[1] === 1 ? '' : 's') + ' \u2014 click to show';
        const mk = () => html`<div key=${key} class="skip" hidden=${opened}
          onClick=${() => { S.ui.folds[foldKey] = true; emit(); }}>${label}</div>`;
        oldR.push(mk()); newR.push(mk()); uniR.push(mk());
        return;
      }
      // Hunk header before the first row of each hunk (fresh vnode per pane:
      // one vnode cannot mount in two places).
      const hi = r[8];
      if (hi != null && hi >= 0 && hi !== lastHunk && hunks[hi]) {
        lastHunk = hi;
        const h = hunks[hi];
        const hOn = hsel === null || hsel.indexOf(h.index) >= 0;
        const range = '@@ -' + h.a_start + ',' + h.a_count + ' +' + h.b_start + ',' + h.b_count + ' @@';
        const savedCmt = R ? getHunkComment(R.id, S.diffRel, h.index) : '';
        const isEditingCmt = !!(pending && openHC && openHC.rel === S.diffRel && openHC.hunk === h.index);
        const toggleCmt = () => {
          if (isEditingCmt) S.ui.openHunkComment = null;
          else S.ui.openHunkComment = { rel: S.diffRel, hunk: h.index };
          emit();
        };
        const mkH = (off) => html`<div key=${key + off} class=${'hunk-head' + (!hOn ? ' off' : '')}>
          ${canSelect ? html`<input type="checkbox" checked=${hOn}
            title=${PDC.t('gui.diff.hunk_title', null, 'accept this hunk only')}
            onChange=${(e) => toggleHunk(S.diffRel, h.index, e.target.checked)} />` : null}
          <span>${PDC.t('gui.diff.hunk', { n: h.index + 1 }, 'Hunk ' + (h.index + 1))}</span>
          <span class="hunk-range">${range}</span>
          ${pending && off !== 'a' ? html`
            <button type="button" class=${'ghost small hunk-cmt-btn' + (savedCmt.trim() ? ' has' : '')}
                    title=${PDC.t('gui.diff.hunk_comment_title', null, 'Add inline review comment for this hunk')}
                    onClick=${toggleCmt}>
              ${savedCmt.trim()
                ? '\uD83D\uDCAC ' + PDC.t('gui.diff.edit_comment', null, 'Comment')
                : '+ ' + PDC.t('gui.diff.add_comment', null, 'Comment')}
            </button>` : null}
          <span class="tally"><span class="a">+${h.added}</span> <span class="r">\u2212${h.removed}</span></span>
        </div>`;
        oldR.push(mkH('a')); newR.push(mkH('b')); uniR.push(mkH('u'));
        if (pending && (isEditingCmt || savedCmt.trim())) {
          const mkCmtBox = (off) => html`<div key=${key + 'cmt' + off} class="hunk-cmt-box">
            ${isEditingCmt ? html`
              <textarea rows="2" class="hunk-cmt-input"
                        placeholder=${PDC.t('gui.diff.hunk_comment_ph', null, 'Describe the revision you want for this hunk\u2026')}
                        value=${savedCmt}
                        onInput=${(e) => setHunkComment(R.id, S.diffRel, h.index, e.target.value)}></textarea>
              <div class="row" style="gap:6px;justify-content:flex-end;margin-top:4px">
                <button type="button" class="small" onClick=${() => { setHunkComment(R.id, S.diffRel, h.index, ''); S.ui.openHunkComment = null; emit(); }}>
                  ${PDC.t('gui.clear', null, 'Clear')}</button>
                <button type="button" class="small primary" onClick=${() => { S.ui.openHunkComment = null; emit(); }}>
                  ${PDC.t('common.done', null, 'Done')}</button>
              </div>`
            : html`<div class="hunk-cmt-preview" onClick=${toggleCmt}>
                <span class="tag">${PDC.t('gui.diff.comment_tag', null, 'Note')}</span>
                <span>${savedCmt}</span>
              </div>`}
          </div>`;
          newR.push(mkCmtBox('b'));
          uniR.push(mkCmtBox('u'));
        }
      }
      const kind = r[0], show = !r[7] || S.ui.folds[S.diffRel + '#' + r[7]] === true;
      if (kind === 'equal') {
        oldR.push(codeLine('equal', r[1], r[2], show, key));
        newR.push(codeLine('equal', r[3], r[4], show, key));
        uniR.push(uniLine('equal', r[1], r[2], show, key));
      } else if (kind === 'replace') {
        oldR.push(codeLine('replace del', r[1], markedCells(r[2], r[5]), show, key));
        newR.push(codeLine('replace add', r[3], markedCells(r[4], r[6]), show, key));
        uniR.push(uniLine('del', r[1], markedCells(r[2], r[5]), show, key + 'a'));
        uniR.push(uniLine('add', r[3], markedCells(r[4], r[6]), show, key + 'b'));
      } else if (kind === 'delete') {
        oldR.push(codeLine('delete', r[1], r[2], show, key));
        newR.push(codeLine('blank', null, '', show, key));
        uniR.push(uniLine('del', r[1], r[2], show, key));
      } else {
        oldR.push(codeLine('blank', null, '', show, key));
        newR.push(codeLine('insert', r[3], r[4], show, key));
        uniR.push(uniLine('add', r[3], r[4], show, key));
      }
    });
    return { oldRows: oldR, newRows: newR, uniRows: uniR };
  }, [D, S.diffRel, foldSig, hselSig, canSelect, commentSig]);

  if (!R) {
    return html`
      <div class="placeholder">
        <b>No proposed changes yet.</b><br />
        Run a <b>Task/Edit</b> in <i>Review</i> mode: the model's edits appear
        here, old code beside updated code, for you to accept or reject.
      </div>`;
  }
  const editable = R.files.filter((f) => !f.source);
  const nSel = R.partial_ok ? editable.filter((f) => {
    if (S.sel[f.rel] === false) return false;
    const hs = hselOf(f.rel);
    return hs === null || hs.length > 0;
  }).length : editable.length;
  const acceptLabel = !R.partial_ok || nSel === editable.length
    ? (editable.length > 1 ? PDC.t('gui.diff.accept_all', null, 'Accept all') : PDC.t('gui.diff.accept', null, 'Accept'))
    : PDC.t('gui.diff.accept_n_of_m', { n: nSel, m: editable.length }, 'Accept ' + nSel + ' of ' + editable.length);
  const partialHunkSummary = (() => {
    let acc = 0, tot = 0, anyPartial = false;
    const ah = R.accepted_hunks || {};
    editable.forEach((f) => {
      const hs = f.hunks || [];
      if (!hs.length) return;
      const sel = pending ? hselOf(f.rel) : (Array.isArray(f.accepted_hunks) ? f.accepted_hunks : (Array.isArray(ah[f.rel]) ? ah[f.rel] : null));
      tot += hs.length;
      if (sel !== null) {
        acc += sel.length;
        if (sel.length < hs.length) anyPartial = true;
      } else if (!pending || S.sel[f.rel] !== false) {
        acc += hs.length;
      }
    });
    return (anyPartial && tot > 0) ? ('accepted ' + acc + ' of ' + tot + ' hunks') : '';
  })();
  return html`
    <div class="diffwrap">
      <div id="reviewBar">
        <b id="reviewTitle" title=${R.task || ''}>${R.task || PDC.t('gui.diff.proposed_changes', null, 'Proposed changes')}</b>
        ${!pending ? html`<span class=${'badge-out ' + R.outcome}>
            ${R.outcome === 'applied' ? (partialHunkSummary || PDC.t('gui.diff.accepted', null, 'accepted')) : R.outcome === 'cancelled' ? PDC.t('gui.diff.rejected', null, 'rejected') : R.outcome}</span>` : null}
        ${!pending && (R.unaccepted || []).length ? html`
          <span class="badge-out unaccepted"
                title=${R.unaccepted.map((c) => c + ': ' + ((R.clause_texts || {})[c] || '')).join('\n')}>
            clause(s) left open: ${R.unaccepted.join(', ')}</span>` : null}
        <div id="reviewActions">
          <button class="ghost small" title=${PDC.t('gui.diff.collapse_title', null, 'collapse the diff (Chat stays full-width)')}
                  onClick=${() => { S.ui.diffOpen = false; emit(); }}>\u29C9 ${PDC.t('gui.collapse', null, 'Collapse')}</button>
          <span id="diffViewToggle" title=${PDC.t('gui.diff.layout_title', null, 'diff layout: two panes or one unified column')}>
            <button class=${'small' + (unified ? '' : ' on')} onClick=${() => setDiffMode('split')}>${PDC.t('gui.diff.side_by_side', null, 'Side by side')}</button>
            <button class=${'small' + (unified ? ' on' : '')} onClick=${() => setDiffMode('unified')}>${PDC.t('gui.diff.unified', null, 'Unified')}</button>
          </span>
          ${pending ? html`
            <button class="small" id="editBtn" hidden=${!R.partial_ok} disabled=${!!S.ui.reviewBusy}
                    title=${PDC.t('gui.diff.edit_title', null, 'edit the proposed code for the selected file by hand before accepting')}
                    onClick=${toggleEdit}>${S.editing ? '\u2716 ' + PDC.t('gui.diff.show_diff', null, 'Show diff') : '\u270E ' + PDC.t('gui.diff.edit_proposed', null, 'Edit proposed')}</button>
            <button class="small" id="reloadReviewBtn" disabled=${!!S.ui.reviewBusy}
                    title=${PDC.t('gui.diff.reload_title', null, 'recompute diffs against current files on disk')}
                    onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>
            ${allComments.length ? html`
              <button class="small" id="requestRevisionBtn" disabled=${!!S.ui.reviewBusy}
                      title=${PDC.t('gui.diff.request_revision_title', null, 'Reject this patch and send your inline hunk comments for a targeted revision')}
                      onClick=${requestRevision}>
                \u270E ${PDC.t('gui.diff.request_revision', { count: allComments.length }, 'Request Revision (' + allComments.length + ')')}
              </button>` : null}
            <button class="small danger" id="rejectReviewBtn" disabled=${!!S.ui.reviewBusy}
                    onClick=${() => decide('reject')}>${R.files.length > 1 ? PDC.t('gui.diff.reject_all', null, 'Reject all') : PDC.t('gui.diff.reject', null, 'Reject')}</button>
            <button class="small primary" id="acceptReviewBtn" disabled=${!!S.ui.reviewBusy || nSel === 0}
                    title=${PDC.picardTitle(acceptLabel) || null}
                    onClick=${() => decide('apply')}>${S.ui.reviewBusy ? PDC.t('gui.diff.applying', null, 'Applying\u2026') : PDC.picardText(acceptLabel)}</button>` : null}
        </div>
      </div>
      ${pending && S.ui.reviewConflict ? html`
        <div class="review-conflict" id="reviewConflictBanner" role="alert">
          <span>${S.ui.reviewConflict}</span>
          <button class="small primary" disabled=${!!S.ui.reviewBusy} onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>
        </div>` : null}
      <div id="fileStrip">
        ${R.files.map((f) => html`
          <div key=${f.rel} class=${'fileitem' + (f.rel === S.diffRel ? ' on' : '') + (f.source ? ' source' : '')}
               title=${f.message || ''} onClick=${() => switchDiffFile(f.rel, false)}>
            ${pending && R.partial_ok && !f.source ? html`
              <input type="checkbox" checked=${S.sel[f.rel] !== false} title="include in Accept"
                     ref=${(el) => { if (el) { const hs = hselOf(f.rel); el.indeterminate = S.sel[f.rel] !== false && hs !== null && hs.length > 0; } }}
                     onclick=${(e) => e.stopPropagation()}
                     onchange=${(e) => toggleFileSel(f.rel, e.target.checked)} />` : null}
            <span>${f.rel}</span>
            ${(f.clauses || []).map((c) => html`
              <span key=${c} class="clause" title=${(R.clause_texts || {})[c] || c}>${c}</span>`)}
            ${f.edited ? html`<span class="muted">(edited)</span>` : null}
            ${(() => {
              const hs = f.hunks || [];
              if (!hs.length) return null;
              const ah = R.accepted_hunks || {};
              const sel = pending ? hselOf(f.rel) : (Array.isArray(f.accepted_hunks) ? f.accepted_hunks : (Array.isArray(ah[f.rel]) ? ah[f.rel] : null));
              if (sel !== null && sel.length > 0 && sel.length < hs.length) {
                return html`<span class="muted small-text">(accepted ${sel.length} of ${hs.length} hunks)</span>`;
              }
              return null;
            })()}
            <span class="a">+${f.added}</span><span class="r">\u2212${f.removed}</span>
            ${pending && !f.source && R.partial_ok ? html`
              <button class="fedit" title="edit this file's proposed code"
                      onClick=${(e) => {
                        e.stopPropagation();
                        switchDiffFile(f.rel, true);
                      }}>\u270E</button>` : null}
          </div>`)}
      </div>
      ${!D ? html`<div class="tip">${R.files.length ? 'Loading\u2026' : 'No files in this review.'}</div>` : (unified ? html`
        <div id="panes" class="unified">
          <div class="pane">
            <div class="pane-head"><span>${S.diffRel}</span><span>\u2212${D.removed} / +${D.added} lines</span></div>
            <div class="code" hidden=${S.editing}>${uniRows}</div>
            <textarea id="editBox" spellcheck="false" hidden=${!S.editing}
                      value=${editDraft}
                      onInput=${(e) => setEditDraft(e.target.value)}
                      ref=${(el) => { editBox.current = el; if (el && S.editing && el.value !== editDraft) el.value = editDraft; }}></textarea>
          </div>
        </div>` : html`
        <div id="panes">
          <div class="pane">
            <div class="pane-head"><span>Old code</span><span>\u2212${D.removed} lines</span></div>
            <div class="code" ref=${oldRef}>${oldRows}</div>
          </div>
          <div class="pane">
            <div class="pane-head"><span>Updated code</span><span>+${D.added} lines</span></div>
            <div class="code" ref=${newRef} hidden=${S.editing}>${newRows}</div>
            <textarea id="editBox" spellcheck="false" hidden=${!S.editing}
                      value=${editDraft}
                      onInput=${(e) => setEditDraft(e.target.value)}
                      ref=${(el) => { editBox.current = el; if (el && S.editing && el.value !== editDraft) el.value = editDraft; }}></textarea>
          </div>
        </div>`)}
    </div>`;
}


export { hselOf, fileHunks, toggleHunk, toggleFileSel, loadReview, loadDiffFile, reloadReview, decide, editBox, toggleEdit, cpTime, fetchCheckpoints, loadCheckpoints, restoreCheckpoint, branchFromCheckpoint, openGitDialog, openCheckpointsDialog, openArena, setDiffMode, markedCells, codeLine, uniLine, DiffPane, ReviewPane };
