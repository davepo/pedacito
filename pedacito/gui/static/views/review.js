// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Review diff drawer, checkpoints/undo and the arena modal.

import { html, render, useCallback, useEffect, useMemo, useRef, useState } from '../vendor.js';
import { PDC, S, add, clear, copyText, diffMode, emit, h, job, loadFiles, loadRunnerTargets, refreshState, setPromptDraft, setView } from '../app.js';
import { ArtifactsPane } from './artifacts.js';
import { handleTablistKeyDown } from './workspace.js';

function hselOf(rel) {
  if (S.sel[rel] === false) return [];
  const v = S.hsel[rel];
  return Array.isArray(v) ? v : null;
}

function reviewSelection(review, file) {
  if (!file || file.source || !review.partial_ok) return null;
  if (review.pending) return hselOf(file.rel);
  return file.accepted_hunks ?? review.accepted_hunks?.[file.rel] ?? null;
}

// Mirror review.reconstruct_from_hunks on the packed diff. Folded lines are
// real rows; only the skip marker is synthetic. Keep the hunk header even
// when an unchecked insertion contributes no rows, so it can be reselected.
function selectedDiff(diff, selection) {
  if (!diff || selection === null) return diff;
  const selected = new Set(selection);
  const lines = [];
  let added = 0, removed = 0;
  const rows = diff.rows.map((row) => {
    if (row[0] === 'skip') return row;
    let [kind, , before, , after] = row;
    if (!selected.has(row[8])) {
      if (kind === 'insert') return ['omit', ...row.slice(1)];
      kind = 'equal';
      after = before;
    }
    if (kind === 'replace' || kind === 'insert') added++;
    if (kind === 'replace' || kind === 'delete') removed++;
    if (kind !== 'delete') lines.push(after);
    return [kind, row[1], before, kind === 'delete' ? null : lines.length, after,
      row[5], row[6], row[7], row[8]];
  });
  return { ...diff, rows, after: lines.join('\n'), added, removed };
}


function fileHunks(rel) {
  const f = ((S.review && S.review.files) || []).find((x) => x.rel === rel);
  if (f && Array.isArray(f.hunks) && f.hunks.length) return f.hunks;
  if (S.diff && S.diffRel === rel && Array.isArray(S.diff.hunks)) return S.diff.hunks;
  return [];
}


function toggleHunk(rel, idx, on) {
  if (S.ui.reviewBusy) return;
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
  if (S.ui.reviewBusy) return;
  S.sel[rel] = on;
  if (on) delete S.hsel[rel]; else S.hsel[rel] = [];
  emit();
}


let _commentSeq = 0;

function hashStr(str) {
  const s = String(str == null ? '' : str);
  let h1 = 0x811c9dc5;
  let h2 = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    h1 ^= c;
    h1 = Math.imul(h1, 0x01000193);
    h2 ^= (c + i) & 0xffff;
    h2 = Math.imul(h2, 0x01000193);
  }
  return (h1 >>> 0).toString(16).padStart(8, '0') + (h2 >>> 0).toString(16).padStart(8, '0');
}

function computeRevisionToken(rid, rel, diff) {
  if (!diff) return String(rid || '') + ':' + String(rel || '') + ':empty';
  const hunksSig = (diff.hunks || []).map((hk) => (
    [hk.index, hk.a_start, hk.a_count, hk.b_start, hk.b_count, hk.added, hk.removed].join(',')
  )).join(';');
  const afterHash = hashStr(diff.after || '');
  const rowsSig = hashStr((diff.rows || []).map((r) => (
    r[0] === 'skip' ? ('S:' + r[1]) : (r[0] + ':' + (r[2] || '') + '\u0000' + (r[4] || ''))
  )).join('\n'));
  return String(rid || '') + ':' + String(rel || '') + ':' + afterHash + ':' + rowsSig + ':' + hashStr(hunksSig);
}

function buildHunkAnchor(hunk, rows) {
  const rlist = Array.isArray(rows) ? rows : [];
  const indices = Array.isArray(hunk && hunk.rows) ? hunk.rows : [];
  const hunkRows = [];
  if (indices.length) {
    indices.forEach((ri) => { if (rlist[ri]) hunkRows.push(rlist[ri]); });
  } else if (hunk && hunk.index != null) {
    rlist.forEach((r) => { if (r && r[0] !== 'skip' && r[8] === hunk.index) hunkRows.push(r); });
  }
  const changedLines = [];
  let firstChangedIdx = -1;
  let lastChangedIdx = -1;
  hunkRows.forEach((r, idx) => {
    const kind = r[0];
    if (kind === 'replace') {
      if (firstChangedIdx < 0) firstChangedIdx = idx;
      lastChangedIdx = idx;
      changedLines.push('~:' + (r[2] || '') + '\u0000' + (r[4] || ''));
    } else if (kind === 'delete') {
      if (firstChangedIdx < 0) firstChangedIdx = idx;
      lastChangedIdx = idx;
      changedLines.push('-:' + (r[2] || ''));
    } else if (kind === 'insert') {
      if (firstChangedIdx < 0) firstChangedIdx = idx;
      lastChangedIdx = idx;
      changedLines.push('+:' + (r[4] || ''));
    }
  });
  const ctxBefore = firstChangedIdx > 0
    ? hunkRows.slice(Math.max(0, firstChangedIdx - 3), firstChangedIdx)
        .filter((r) => r[0] === 'equal')
        .map((r) => String(r[2] || ''))
    : [];
  const ctxAfter = lastChangedIdx >= 0
    ? hunkRows.slice(lastChangedIdx + 1, lastChangedIdx + 4)
        .filter((r) => r[0] === 'equal')
        .map((r) => String(r[2] || ''))
    : [];
  let preview = '';
  for (let i = 0; i < hunkRows.length; i++) {
    const r = hunkRows[i];
    if (r[0] === 'insert' && String(r[4] || '').trim()) { preview = '+ ' + String(r[4]).trim(); break; }
    if (r[0] === 'replace' && String(r[4] || r[2] || '').trim()) { preview = '~ ' + String(r[4] || r[2]).trim(); break; }
    if (r[0] === 'delete' && String(r[2] || '').trim()) { preview = '- ' + String(r[2]).trim(); break; }
  }
  if (!preview && changedLines.length) preview = changedLines[0].replace('\u0000', ' -> ');
  const header = '@@ -' + (hunk.a_start || 0) + ',' + (hunk.a_count || 0)
    + ' +' + (hunk.b_start || 0) + ',' + (hunk.b_count || 0) + ' @@';
  const changedDigest = hashStr(changedLines.join('\n'));
  const fullDigest = hashStr([
    'B:' + ctxBefore.join('\n'),
    'C:' + changedLines.join('\n'),
    'A:' + ctxAfter.join('\n'),
  ].join('\n---\n'));
  return {
    index: hunk.index,
    aStart: hunk.a_start,
    aCount: hunk.a_count,
    bStart: hunk.b_start,
    bCount: hunk.b_count,
    header,
    preview: preview.slice(0, 120),
    changedLines,
    ctxBefore,
    ctxAfter,
    changedDigest,
    fullDigest,
  };
}

function reviewCommentsMap(rid) {
  if (!S.ui.reviewComments) S.ui.reviewComments = {};
  const key = String(rid || '');
  if (!S.ui.reviewComments[key]) S.ui.reviewComments[key] = {};
  return S.ui.reviewComments[key];
}

function fileCommentList(rid, rel) {
  const map = reviewCommentsMap(rid);
  const entry = map[rel];
  if (Array.isArray(entry)) return entry;
  if (entry && typeof entry === 'object') {
    const migrated = [];
    Object.keys(entry).sort((a, b) => Number(a) - Number(b)).forEach((hk) => {
      const txt = String(entry[hk] || '');
      if (txt.trim()) {
        migrated.push({
          id: 'hc_legacy_' + (++_commentSeq),
          file: rel,
          text: txt,
          hunkIndex: Number(hk),
          originalHunkIndex: Number(hk),
          stale: false,
          staleReason: '',
          revToken: '',
          anchor: null,
        });
      }
    });
    map[rel] = migrated;
    return migrated;
  }
  map[rel] = [];
  return map[rel];
}

function getHunkCommentRecord(rid, rel, hunkIdx) {
  const list = fileCommentList(rid, rel);
  return list.find((c) => !c.stale && c.hunkIndex === hunkIdx) || null;
}

function getHunkComment(rid, rel, hunkIdx) {
  const rec = getHunkCommentRecord(rid, rel, hunkIdx);
  return rec ? rec.text : '';
}

function setHunkComment(rid, rel, hunkIdx, text, diff) {
  const list = fileCommentList(rid, rel);
  const idx = list.findIndex((c) => !c.stale && c.hunkIndex === hunkIdx);
  const val = String(text || '');
  if (!val.trim()) {
    if (idx >= 0) list.splice(idx, 1);
    emit();
    return;
  }
  const activeDiff = diff || (S.diff && S.diffRel === rel ? S.diff : null);
  const hunks = (activeDiff && activeDiff.hunks) || fileHunks(rel);
  const hunk = hunks.find((hk) => hk.index === hunkIdx) || null;
  const existing = idx >= 0 ? list[idx] : null;
  const anchor = (hunk && activeDiff)
    ? buildHunkAnchor(hunk, activeDiff.rows)
    : (existing ? existing.anchor : null);
  const revToken = activeDiff ? computeRevisionToken(rid, rel, activeDiff) : (existing ? existing.revToken : '');
  const next = {
    id: existing ? existing.id : ('hc_' + (++_commentSeq) + '_' + (anchor ? anchor.changedDigest.slice(0, 8) : hunkIdx)),
    file: rel,
    text: val,
    hunkIndex: hunkIdx,
    originalHunkIndex: existing ? existing.originalHunkIndex : hunkIdx,
    stale: false,
    staleReason: '',
    revToken,
    anchor,
  };
  if (idx >= 0) list[idx] = next;
  else list.push(next);
  emit();
}

function _contextScore(a, b) {
  if (!a || !b) return 0;
  let score = 0;
  const ab = a.ctxBefore || [], bb = b.ctxBefore || [];
  const aa = a.ctxAfter || [], ba = b.ctxAfter || [];
  for (let i = 0; i < Math.min(ab.length, bb.length); i++) {
    if (ab[ab.length - 1 - i] === bb[bb.length - 1 - i]) score += 1;
  }
  for (let i = 0; i < Math.min(aa.length, ba.length); i++) {
    if (aa[i] === ba[i]) score += 1;
  }
  return score;
}

function reanchorFileComments(rid, rel, diff) {
  const list = fileCommentList(rid, rel);
  if (!list.length || !diff) return false;
  const revToken = computeRevisionToken(rid, rel, diff);
  if (list.every((c) => c.revToken === revToken)) return false;

  const anchors = (diff.hunks || []).map((hk) => buildHunkAnchor(hk, diff.rows));
  const claimed = new Set();
  const openHC = S.ui.openHunkComment;

  list.forEach((c) => {
    if (c.revToken === revToken) {
      if (!c.stale && c.hunkIndex != null) claimed.add(c.hunkIndex);
      return;
    }
    const prevIdx = c.hunkIndex;
    let best = null;

    if (c.anchor) {
      const avail = anchors.filter((a) => !claimed.has(a.index));
      // 1. Exact full context + changed lines match
      const fullMatches = avail.filter((a) => a.fullDigest === c.anchor.fullDigest);
      if (fullMatches.length) {
        fullMatches.sort((x, y) => (
          (Math.abs((x.bStart || 0) - (c.anchor.bStart || 0)) + Math.abs(x.index - (c.originalHunkIndex || 0)))
          - (Math.abs((y.bStart || 0) - (c.anchor.bStart || 0)) + Math.abs(y.index - (c.originalHunkIndex || 0)))
        ));
        best = fullMatches[0];
      } else if (c.anchor.changedLines && c.anchor.changedLines.length) {
        // 2. Exact changed lines match (even when context shifted or nearby hunks split/merged)
        const changedMatches = avail.filter((a) => a.changedDigest === c.anchor.changedDigest);
        if (changedMatches.length) {
          changedMatches.sort((x, y) => {
            const scDiff = _contextScore(y, c.anchor) - _contextScore(x, c.anchor);
            if (scDiff !== 0) return scDiff;
            return Math.abs((x.bStart || 0) - (c.anchor.bStart || 0)) - Math.abs((y.bStart || 0) - (c.anchor.bStart || 0));
          });
          best = changedMatches[0];
        }
      }
    }

    if (best) {
      c.hunkIndex = best.index;
      c.stale = false;
      c.staleReason = '';
      c.revToken = revToken;
      c.anchor = best;
      claimed.add(best.index);
      if (openHC && openHC.rel === rel && openHC.hunk === prevIdx) {
        S.ui.openHunkComment = { rel, hunk: best.index };
      }
    } else {
      if (openHC && openHC.rel === rel && openHC.hunk === prevIdx) {
        S.ui.openHunkComment = null;
      }
      c.hunkIndex = null;
      c.stale = true;
      c.staleReason = anchors.length
        ? PDC.t('gui.diff.stale_changed', null,
            PDC.lang === 'es'
              ? 'El bloque cambió o se dividió tras recalcular el diff; vuelve a anclarlo o descártalo antes de enviar.'
              : 'Hunk changed or split after re-diff; re-attach or discard before submitting.')
        : PDC.t('gui.diff.stale_removed', null,
            PDC.lang === 'es'
              ? 'El cambio original ya no está presente en el diff.'
              : 'Original change is no longer present in the diff.');
      c.revToken = revToken;
    }
  });
  return true;
}

function reattachComment(rid, rel, commentId, targetHunkIdx, diff) {
  const list = fileCommentList(rid, rel);
  const c = list.find((x) => x.id === commentId);
  if (!c) return;
  const activeDiff = diff || (S.diff && S.diffRel === rel ? S.diff : null);
  const hunks = (activeDiff && activeDiff.hunks) || fileHunks(rel);
  const hunk = hunks.find((hk) => hk.index === Number(targetHunkIdx));
  if (!hunk) return;
  // Remove any existing anchored comment on targetHunkIdx to avoid slot collision, or merge text
  const existingIdx = list.findIndex((x) => x.id !== commentId && !x.stale && x.hunkIndex === hunk.index);
  if (existingIdx >= 0) {
    const merged = (list[existingIdx].text || '').trim();
    if (merged && merged !== c.text.trim()) {
      c.text = merged + '\n' + c.text;
    }
    list.splice(existingIdx, 1);
  }
  c.hunkIndex = hunk.index;
  c.stale = false;
  c.staleReason = '';
  if (activeDiff) {
    c.anchor = buildHunkAnchor(hunk, activeDiff.rows);
    c.revToken = computeRevisionToken(rid, rel, activeDiff);
  }
  emit();
}

function discardComment(rid, rel, commentId) {
  const list = fileCommentList(rid, rel);
  const idx = list.findIndex((x) => x.id === commentId);
  if (idx >= 0) {
    list.splice(idx, 1);
    emit();
  }
}

function listReviewComments(rid) {
  const map = reviewCommentsMap(rid);
  const out = [];
  Object.keys(map).sort().forEach((rel) => {
    const list = fileCommentList(rid, rel);
    const sorted = list.slice().sort((a, b) => {
      const ai = a.stale ? 1e9 + (a.originalHunkIndex || 0) : (a.hunkIndex || 0);
      const bi = b.stale ? 1e9 + (b.originalHunkIndex || 0) : (b.hunkIndex || 0);
      return ai - bi;
    });
    sorted.forEach((c) => {
      const txt = String(c.text || '').trim();
      if (!txt) return;
      out.push({
        id: c.id,
        file: rel,
        hunk: c.stale ? null : c.hunkIndex,
        original_hunk: c.originalHunkIndex,
        stale: !!c.stale,
        rev_token: c.revToken || '',
        anchor_digest: c.anchor ? c.anchor.changedDigest : '',
        anchor_header: c.anchor ? c.anchor.header : '',
        anchor_preview: c.anchor ? c.anchor.preview : '',
        text: txt,
      });
    });
  });
  return out;
}

function getStaleComments(rid) {
  return listReviewComments(rid).filter((c) => c.stale);
}

function isAlreadyResolvedResponse(j) {
  if (!j) return false;
  if (j.already_resolved === true || j.code === 'already_resolved') return true;
  if (j.conflict) return false;
  const detail = String(j.detail || '');
  return /already[_\s-]*(resolved|closed|decided|applied|rejected)|no longer valid|can'?t be (reloaded|edited)/i.test(detail);
}

function hasUnsavedEditDraft() {
  if (!S.editing) return false;
  const ed = S.ui.editDraft;
  const cur = editBox.current ? editBox.current.value : (ed ? ed.text : '');
  const base = ed ? (ed.baseAfter || '') : ((S.diff && S.diff.after) || '');
  return cur !== base;
}

function reanchorOtherCommentedFiles(rid, activeRel) {
  const map = reviewCommentsMap(rid);
  Object.keys(map).forEach((rel) => {
    if (rel === activeRel) return;
    const list = fileCommentList(rid, rel);
    if (!list.length) return;
    PDC.api('/api/review/file?id=' + encodeURIComponent(rid) + '&rel=' + encodeURIComponent(rel)).then((d) => {
      if (d && d._status === 200 && S.review && S.review.id === rid) {
        if (reanchorFileComments(rid, rel, d)) emit();
      }
    }).catch(() => {});
  });
}

function _submitRequestRevision(comments) {
  if (!S.review || S.ui.reviewBusy) return;
  const rid = S.review.id;
  const payloadComments = comments.map((c) => ({
    file: c.file,
    hunk: c.stale ? null : c.hunk,
    original_hunk: c.original_hunk,
    stale: !!c.stale,
    rev_token: c.rev_token || '',
    anchor_digest: c.anchor_digest || '',
    text: c.stale
      ? ('[Stale — originally Hunk #' + ((c.original_hunk || 0) + 1) + '] ' + c.text)
      : c.text,
  }));
  S.ui.reviewBusy = true;
  emit();
  PDC.api('/api/review/request-revision', {
    id: rid,
    comments: payloadComments,
  }).then((j) => {
    if (!j || !j.ok) {
      const detail = (j && j.detail) || PDC.t('gui.diff.revision_failed', null, 'Could not request revision.');
      if (isAlreadyResolvedResponse(j) || (j && j._status === 404)) {
        S.ui.reviewConflict = '';
        PDC.toast(detail, true);
        loadReview(true);
        refreshState();
        return;
      }
      PDC.toast(detail, true);
      return;
    }
    if (S.ui.reviewComments) delete S.ui.reviewComments[String(rid)];
    S.ui.openHunkComment = null;
    S.ui.reviewConflict = '';
    PDC.toast(j.queued
      ? PDC.t('gui.diff.revision_queued', null, 'Revision queued with your review comments.')
      : PDC.t('gui.diff.revision_started', null, 'Revision started with your review comments.'));
    loadReview(true);
    refreshState();
    setView('chat');
  }).catch((err) => {
    PDC.toast((err && err.message) || PDC.t('gui.diff.revision_failed', null, 'Could not request revision.'), true);
  }).finally(() => {
    S.ui.reviewBusy = false;
    emit();
  });
}

function requestRevision() {
  if (!S.review || S.ui.reviewBusy) return;
  if (S.editing) {
    if (hasUnsavedEditDraft()) {
      PDC.toast(PDC.t('gui.diff.save_or_discard_first', null,
        PDC.lang === 'es'
          ? 'Guarda o descarta tus cambios sin guardar primero.'
          : 'Click "\u2716 Show diff" to save or discard your edit first.'), true);
      return;
    }
    S.editing = false;
    S.ui.editDraft = null;
    S.ui.editError = '';
  }
  const comments = listReviewComments(S.review.id);
  if (!comments.length) {
    PDC.toast(PDC.t('gui.diff.need_comment', null, 'Add at least one hunk comment before requesting a revision.'), true);
    return;
  }
  const stale = comments.filter((c) => c.stale);
  if (stale.length) {
    const body = h('div', { style: 'display:flex;flex-direction:column;gap:8px' },
      h('p', {
        style: 'margin:0',
        text: PDC.t('gui.diff.stale_modal_intro', { count: stale.length },
          PDC.lang === 'es'
            ? stale.length + ' comentario(s) quedaron desactualizados al cambiar el diff y ya no están anclados a un bloque:'
            : stale.length + ' comment(s) became stale after the diff changed and are no longer anchored to a hunk:'),
      }),
      h('ul', { style: 'margin:0;padding-left:18px;font-size:12.5px' },
        stale.map((sc) => h('li', {
          text: sc.file + ' (Hunk #' + ((sc.original_hunk || 0) + 1) + '): ' + sc.text,
        }))),
    );
    const cancelSem = PDC.t('gui.cancel', null, PDC.lang === 'es' ? 'Cancelar' : 'Cancel');
    PDC.modal(
      PDC.t('gui.diff.stale_modal_title', null,
        PDC.lang === 'es' ? 'Comentarios desactualizados' : 'Stale review comments'),
      body,
      [
        { label: PDC.personaLabel('cancel', cancelSem), title: PDC.picardTitle(cancelSem) || null },
        {
          label: PDC.t('gui.diff.send_unanchored', null,
            PDC.lang === 'es' ? 'Enviar sin anclaje' : 'Send as unanchored'),
          primary: true,
          onclick: () => { _submitRequestRevision(comments); },
        },
      ],
      { narrow: true }
    );
    return;
  }
  _submitRequestRevision(comments);
}


function loadReview(force) {
  return PDC.api('/api/review').then((j) => {
    const meta = j.review || null;
    const isNew = !!meta && (!S.review || meta.id !== S.review.id);
    const changed = meta ? (!!force || isNew || meta.outcome !== S.review.outcome)
                         : !!S.review;
    const wasEditing = !!S.editing;
    S.review = meta;
    if (!meta) {
      S.diff = null;
      S.editing = false;
      S.ui.editDraft = null;
      S.ui.editError = '';
      S.ui.reviewConflict = '';
      emit();
      return;
    }
    if (!meta.pending && wasEditing) {
      S.editing = false;
      S.editAfterLoad = false;
      S.ui.editDraft = null;
      S.ui.editError = '';
      PDC.toast('Review already resolved (' + (meta.outcome || 'done') + '); editor closed.');
    }
    if (!changed) { emit(); return; }
    if (isNew || !meta.pending) {
      S.editing = false;
      S.editAfterLoad = false;
      S.ui.editDraft = null;
      S.ui.editError = '';
    } else if (!S.editing) {
      S.editAfterLoad = false;
    }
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
          if (kept.length < valid.size) nextHsel[f.rel] = kept;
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


let diffRequest = 0;
function loadDiffFile(rel) {
  if (!S.review) return;
  const request = ++diffRequest;
  const rid = S.review.id;
  S.diffRel = rel; S.diff = null; S.ui.folds = {};
  emit();
  PDC.api('/api/review/file?id=' + rid + '&rel=' + encodeURIComponent(rel)).then((d) => {
    if (request !== diffRequest || S.review?.id !== rid || S.diffRel !== rel) return;
    S.diff = d._status === 200 ? d : null;
    if (S.diff && S.review && S.review.id === rid) {
      reanchorFileComments(rid, rel, S.diff);
    }
    if (S.editAfterLoad) {                // the \u270E on a file-strip row
      S.editAfterLoad = false;
      S.editing = false;
      if (S.diff) toggleEdit();
    }
    emit();
  });
}


function reloadReview() {
  if (!S.review || S.ui.reviewBusy) return;
  if (S.editing && hasUnsavedEditDraft()) {
    PDC.toast(PDC.t('gui.diff.save_or_discard_first', null,
      PDC.lang === 'es'
        ? 'Guarda o descarta tus cambios sin guardar antes de recargar.'
        : 'Save or discard your unsaved edits before reloading.'), true);
    return;
  }
  const rid = S.review.id;
  S.ui.reviewBusy = true;
  emit();
  PDC.api('/api/review/reload', { id: rid }).then((j) => {
    if (!j || !j.ok) {
      const detail = (j && j.detail) || PDC.t('gui.diff.reload_failed', null, 'Could not reload review from disk.');
      if (isAlreadyResolvedResponse(j) || (j && j._status === 404)) {
        S.ui.reviewConflict = '';
        PDC.toast(detail, true);
        loadReview(true);
        refreshState();
        return;
      }
      PDC.toast(detail, true);
      return;
    }
    S.ui.reviewConflict = '';
    const count = (j.reloaded_files || []).length;
    PDC.toast(count
      ? PDC.t('gui.diff.reloaded_n', { n: count }, 'Re-diffed ' + count + ' modified file(s) against disk.')
      : PDC.t('gui.diff.reloaded', null, 'Review refreshed against current disk state.'));
    loadReview(true);
    reanchorOtherCommentedFiles(rid, S.diffRel);
    refreshState();
  }).catch((err) => {
    PDC.toast((err && err.message) || PDC.t('gui.diff.reload_failed', null, 'Could not reload review from disk.'), true);
  }).finally(() => {
    S.ui.reviewBusy = false;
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
    if (j && j.ok) {
      S.ui.reviewConflict = '';
      PDC.toast(action === 'apply' ? j.detail || 'Changes written.' : 'Rejected. No files were changed.');
      loadReview(true); refreshState();
      return;
    }
    const detail = (j && j.detail) || 'failed';
    const resolved = isAlreadyResolvedResponse(j);
    const isConflict = !resolved && (!!(j && j.conflict) || /changed on disk|was created by something else|\(deleted\)/i.test(detail));
    if (resolved) {
      S.ui.reviewConflict = '';
      S.editing = false;
      S.ui.editDraft = null;
      S.ui.editError = '';
      PDC.toast(detail && detail !== 'failed' && detail !== 'bad response'
        ? detail
        : PDC.t('gui.diff.already_resolved', null,
            PDC.lang === 'es'
              ? 'Esta revisión ya fue resuelta; actualizando estado.'
              : 'This review was already resolved; refreshing state.'), true);
      loadReview(true); refreshState();
      return;
    }
    if (isConflict) {
      S.ui.reviewConflict = detail;
      S.ui.diffOpen = true;
    }
    PDC.toast(detail, true);
    loadReview(); refreshState();
  }).catch((err) => {
    PDC.toast((err && err.message) || 'failed', true);
    loadReview(); refreshState();
  }).finally(() => {
    S.ui.reviewBusy = false;
    emit();
  });
}


const editBox = { current: null };


function saveEdit(opts) {
  if (!S.review || !S.diff || !S.editing || S.ui.editSaving) return Promise.resolve(false);
  const rid = S.review.id;
  const rel = S.diffRel;
  const saved = S.ui.editDraft;
  const fallback = (saved && saved.rid === rid && saved.rel === rel) ? saved.text : (S.diff.after || '');
  const baseAfter = (saved && saved.rid === rid && saved.rel === rel) ? saved.baseAfter : (S.diff.after || '');
  const text = editBox.current ? editBox.current.value : fallback;
  S.ui.editDraft = { rid, rel, baseAfter, text };
  S.ui.editSaving = true;
  S.ui.editError = '';
  emit();

  return PDC.api('/api/review/rediff', { id: rid, rel: rel, text: text }).then((d) => {
    if (!d || d._status !== 200 || d.ok === false) {
      const detail = (d && d.detail) || PDC.t('gui.diff.edit_save_failed', null,
        PDC.lang === 'es' ? 'No se pudieron guardar los cambios.' : 'Could not save your edits.');
      S.editing = true;
      S.ui.editDraft = { rid, rel, baseAfter, text };
      S.ui.editError = detail;
      if (isAlreadyResolvedResponse(d)) {
        S.ui.reviewConflict = '';
        PDC.toast(detail, true);
        loadReview(true);
        refreshState();
        return false;
      }
      PDC.toast(detail, true);
      return false;
    }
    S.editing = false;
    S.ui.editDraft = null;
    S.ui.editError = '';
    S.diff = d;
    // A hand edit re-segments the file: refresh hunks, drop any stale
    // hunk selection (it referred to the old segmentation).
    delete S.hsel[rel];
    if (S.review && Array.isArray(S.review.files)) {
      S.review.files.forEach((f) => {
        if (f.rel === rel) {
          f.added = d.added;
          f.removed = d.removed;
          f.edited = true;
          f.hunks = d.hunks || [];
        }
      });
    }
    reanchorFileComments(rid, rel, d);
    if (opts && typeof opts.onSuccess === 'function') opts.onSuccess(d);
    return true;
  }).catch((err) => {
    const detail = (err && err.message) || PDC.t('gui.diff.edit_save_failed', null,
      PDC.lang === 'es' ? 'No se pudieron guardar los cambios.' : 'Could not save your edits.');
    S.editing = true;
    S.ui.editDraft = { rid, rel, baseAfter, text };
    S.ui.editError = detail;
    PDC.toast(detail, true);
    return false;
  }).finally(() => {
    S.ui.editSaving = false;
    emit();
  });
}


function discardEdit() {
  S.editing = false;
  S.ui.editDraft = null;
  S.ui.editError = '';
  emit();
}


function toggleEdit() {
  if (!S.review || !S.diff || S.ui.editSaving) return;
  if (!S.editing) {
    const selection = hselOf(S.diffRel);
    const baseAfter = selectedDiff(S.diff, selection).after || '';
    if (selection !== null && baseAfter.includes('[REDACTED]')) {
      PDC.toast('Cannot edit a redacted partial preview. Select all hunks to edit the proposal.', true);
      return;
    }
    S.ui.editDraft = { rid: S.review.id, rel: S.diffRel, baseAfter, text: baseAfter };
    S.ui.editError = '';
    S.editing = true;
    emit();
    return;
  }
  if (!hasUnsavedEditDraft()) { discardEdit(); return; }
  saveEdit();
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


// ---- WP-9901B Slice 4B: revision-bound Issue-to-PR workflow panel -----------
// A compact collapsible section inside the Git dialog (never the default chat
// screen). Talks to the /api/issue/workflow* routes and stays defensive while
// the backend slice lands: a missing route renders an honest note instead of
// breaking the Git dialog. Module-level `issuePanelState` survives the
// dialog's re-renders (render() clears the body on every reload).
const issuePanelState = {
  open: false, loaded: false, unavailable: false, tasks: [], id: '',
  task: null, notice: '', stale: '',
};

function issuePanelField(obj, ...names) {
  for (let i = 0; i < names.length; i += 1) {
    const v = obj ? obj[names[i]] : undefined;
    if (v !== undefined && v !== null && v !== '') return v;
  }
  return '';
}

function issuePanelCi(task) {
  const ci = (task && task.ci && typeof task.ci === 'object') ? task.ci : {};
  const kind = String(issuePanelField(task, 'ci_state', 'ci_classification', 'ci_status')
    || issuePanelField(ci, 'state', 'classification', 'kind') || '').toLowerCase();
  if (kind.indexOf('queued') >= 0 || kind.indexOf('capacity') >= 0) return 'queued_capacity_delay';
  if (kind.indexOf('code') >= 0 || kind.indexOf('fail') >= 0) return 'code_failure';
  if (kind.indexOf('pass') >= 0 || kind === 'ok' || kind.indexOf('green') >= 0) return 'passed';
  return kind;
}

function issuePanelElapsed(sec) {
  const n = Number(sec || 0);
  if (!n || n < 0) return '';
  if (n < 60) return Math.round(n) + 's';
  if (n < 3600) return Math.floor(n / 60) + 'm ' + Math.round(n % 60) + 's';
  return (n / 3600).toFixed(1) + 'h';
}

function issueToPrPanel() {
  const t = (key, fallback) => PDC.t(key, null, fallback);
  const box = h('details', { class: 'issue-pr-panel' });
  box.open = !!issuePanelState.open;
  box.addEventListener('toggle', () => {
    issuePanelState.open = box.open;
    if (box.open && !issuePanelState.loaded) refresh();
  });
  box.appendChild(h('summary', { class: 'issue-pr-summary' },
    h('span', { class: 'issue-pr-caret', 'aria-hidden': 'true', text: '\u25B8' }),
    h('b', { text: t('gui.issue.panel_title', 'Issue-to-PR workflow') }),
    h('span', { class: 'muted small-text', text: issuePanelState.id ? '(' + issuePanelState.id + ')' : '' })));
  const inner = h('div', { class: 'issue-pr-body' });
  box.appendChild(inner);

  const paint = () => {
    clear(inner);
    if (issuePanelState.stale) {
      inner.appendChild(h('div', { class: 'note-box err issue-pr-stale', role: 'alert',
        text: issuePanelState.stale }));
    }
    if (issuePanelState.notice) {
      inner.appendChild(h('div', { class: 'note-box small-text issue-pr-notice', text: issuePanelState.notice }));
    }
    if (issuePanelState.unavailable) {
      inner.appendChild(h('div', { class: 'muted small-text', text: t('gui.issue.unavailable',
        'Issue-to-PR backend is not available in this build yet (routes missing).') }));
      return;
    }
    // Task picker
    const tasks = issuePanelState.tasks || [];
    const sel = h('select', { class: 'issue-pr-task-select', 'aria-label': t('gui.issue.pick', 'Saved workflow tasks') });
    sel.appendChild(h('option', { value: '', text: t('gui.issue.pick_ph', 'saved tasks\u2026') }));
    tasks.forEach((task) => {
      const tid = String(issuePanelField(task, 'id', 'task_id') || '');
      sel.appendChild(h('option', {
        value: tid,
        text: tid + ' \u00B7 ' + String(issuePanelField(task, 'issue_ref', 'issue') || '')
          + ' \u00B7 ' + String(issuePanelField(task, 'status', 'stage') || ''),
        selected: tid === issuePanelState.id,
      }));
    });
    inner.appendChild(h('div', { class: 'row issue-pr-row' },
      sel,
      h('button', { class: 'small', text: t('gui.issue.load_btn', 'Open'),
        onclick: () => { issuePanelState.id = sel.value; issuePanelState.stale = ''; load(); } }),
      h('button', { class: 'ghost small', text: '\u21BB', title: t('gui.issue.refresh_title', 'Refresh task list'),
        onclick: () => refresh() })));
    if (!tasks.length) {
      inner.appendChild(h('div', { class: 'muted small-text',
        text: t('gui.issue.empty', 'No issue workflow tasks yet.') }));
    }
    // Start form
    const issueRef = h('input', { type: 'text', class: 'issue-pr-input grow',
      placeholder: t('gui.issue.issue_ref_ph', 'issue ref (#123, URL or ID)'), spellcheck: 'false' });
    const briefPath = h('input', { type: 'text', class: 'issue-pr-input grow',
      placeholder: t('gui.issue.brief_ph', 'brief file (optional)'), spellcheck: 'false' });
    const offline = h('input', { type: 'checkbox' });
    inner.appendChild(h('div', { class: 'issue-pr-start' },
      h('div', { class: 'row issue-pr-row' }, issueRef, briefPath),
      h('div', { class: 'row issue-pr-row' },
        h('label', { class: 'chk' }, offline, ' ' + t('gui.issue.offline', 'offline')),
        h('button', { class: 'small primary issue-pr-start-btn', text: t('gui.issue.start_btn', 'Start workflow'),
          onclick: () => {
            const ref = String(issueRef.value || '').trim();
            if (!ref) { PDC.toast(t('gui.issue.need_ref', 'Give an issue ref first.'), true); return; }
            issuePanelState.stale = '';
            act(null, '/api/issue/workflow/start', {
              issue_ref: ref, offline: !!offline.checked,
              brief: String(briefPath.value || '').trim() || undefined,
            });
          } }))));
    // Loaded task
    const task = issuePanelState.task;
    if (!task) {
      inner.appendChild(h('div', { class: 'muted small-text',
        text: t('gui.issue.none_loaded',
          'No task open \u2014 pick one above or start a new workflow.') }));
      return;
    }
    const tid = String(issuePanelField(task, 'id', 'task_id') || issuePanelState.id);
    const ci = issuePanelCi(task);
    const meta = [];
    const status = String(issuePanelField(task, 'status', 'stage', 'state') || '');
    const revision = String(issuePanelField(task, 'revision', 'rev') || '');
    const headSha = String(issuePanelField(task, 'head_sha', 'head', 'sha') || '');
    const elapsed = issuePanelElapsed(issuePanelField(task, 'elapsed_to_verified_sec', 'elapsed_to_verified'));
    const interventions = issuePanelField(task, 'human_interventions', 'interventions');
    meta.push(t('gui.issue.stage', 'Stage') + ': ' + (status || '?'));
    if (revision) meta.push(t('gui.issue.revision', 'Revision') + ': ' + revision);
    if (headSha) meta.push(t('gui.issue.head_sha', 'Head SHA') + ': ' + headSha.slice(0, 12));
    if (elapsed) meta.push(t('gui.issue.elapsed', 'Elapsed to verified') + ': ' + elapsed);
    if (interventions !== '') meta.push(t('gui.issue.interventions', 'Human interventions') + ': ' + String(interventions));
    inner.appendChild(h('div', { class: 'issue-pr-task' },
      h('div', { class: 'row issue-pr-row' },
        h('b', { class: 'mono', text: '#' + tid }),
        h('span', { class: 'issue-pr-issue mono ellip',
          text: String(issuePanelField(task, 'issue_ref', 'issue') || '') }),
        h('span', { class: 'tag issue-stage', text: status || '?' }),
        h('span', { class: 'tag issue-ci ci-' + (ci || 'unknown'),
          title: t('gui.issue.ci_badge', 'CI classification'),
          text: (ci ? ci : t('gui.issue.ci_unknown', 'CI unknown')) }))));
    inner.appendChild(h('div', { class: 'muted small-text issue-pr-meta', text: meta.join(' \u00B7 ') }));
    // Stage actions
    const note = h('input', { type: 'text', class: 'issue-pr-input grow',
      placeholder: t('gui.issue.note_ph', 'feedback / note (optional)'), spellcheck: 'false' });
    const actionBtn = (action, label) => h('button', { class: 'small', text: label,
      onclick: () => act(tid, '/api/issue/workflow/action',
        { id: tid, action, note: String(note.value || '').trim() || undefined }) });
    inner.appendChild(h('div', { class: 'small-text muted', style: 'margin:6px 0 3px',
      text: t('gui.issue.actions_title', 'Stage actions') }));
    inner.appendChild(h('div', { class: 'row wrap issue-pr-actions' },
      actionBtn('reproduce', t('gui.issue.reproduce', 'Reproduce')),
      actionBtn('implement', t('gui.issue.implement', 'Implement')),
      actionBtn('review_hunk', t('gui.issue.review_hunk', 'Review hunk')),
      actionBtn('triage_ci', t('gui.issue.triage_ci', 'Triage CI')),
      actionBtn('review_feedback', t('gui.issue.review_feedback', 'Review feedback')),
      actionBtn('draft_pr', t('gui.issue.draft_pr', 'Draft PR')),
      actionBtn('interrupt', t('gui.issue.interrupt', 'Interrupt')),
      actionBtn('resume', t('gui.issue.resume', 'Resume')),
      note));
    // Approval: revision + head SHA + explicit authority checkbox
    const revInput = h('input', { type: 'text', class: 'issue-pr-input', value: revision,
      placeholder: t('gui.issue.revision', 'Revision'), spellcheck: 'false' });
    const shaInput = h('input', { type: 'text', class: 'issue-pr-input', value: headSha,
      placeholder: t('gui.issue.head_sha', 'Head SHA'), spellcheck: 'false' });
    const authority = h('input', { type: 'checkbox' });
    inner.appendChild(h('div', { class: 'issue-pr-approve' },
      h('div', { class: 'row wrap issue-pr-row' }, revInput, shaInput),
      h('div', { class: 'row issue-pr-row' },
        h('label', { class: 'chk issue-pr-authority' },
          authority, ' ' + t('gui.issue.authorize', 'I authorize remote mutation')),
        h('button', { class: 'small primary', text: t('gui.issue.approve', 'Approve'),
          title: t('gui.issue.approve_hint',
            'Approval is bound to the displayed revision + head SHA; a stale approval is refused.'),
          onclick: () => {
            if (!authority.checked) {
              PDC.toast(t('gui.issue.authority_required',
                'Tick the explicit authorization checkbox first \u2014 approvals never mutate remotely without it.'), true);
              return;
            }
            issuePanelState.stale = '';
            const payload = {
              id: tid,
              revision: String(revInput.value || '').trim(),
              head_sha: String(shaInput.value || '').trim(),
              authority: true,
            };
            PDC.api('/api/issue/workflow/approve', payload).then((j) => {
              if (j && (j.stale || j._status === 409)) {
                issuePanelState.stale = t('gui.issue.stale_msg',
                  'Approval refused: the task moved on (stale revision/head SHA). The task was reloaded \u2014 re-check the values and try again.')
                  + (j.detail ? '\n' + j.detail : '');
                load();
                return;
              }
              if (!j || !j.ok) {
                PDC.toast((j && (j.detail || j.error)) || t('gui.issue.action_failed', 'Action failed.'), true);
                load();
                return;
              }
              issuePanelState.task = j.task || issuePanelState.task;
              issuePanelState.notice = t('gui.issue.approved', 'Approval recorded for the displayed revision.');
              paint();
            }, () => PDC.toast(t('gui.issue.action_failed', 'Action failed.'), true));
          } }))));
  };

  const load = () => {
    const id = String(issuePanelState.id || '').trim();
    if (!id) { paint(); return; }
    PDC.api('/api/issue/workflow?id=' + encodeURIComponent(id)).then((j) => {
      if (!inner.isConnected) return;
      if (!j || !j.ok) {
        issuePanelState.task = null;
        issuePanelState.notice = (j && (j.detail || j.error)) || t('gui.issue.load_failed', 'Could not load that task.');
        paint();
        return;
      }
      issuePanelState.task = j.task || null;
      issuePanelState.notice = '';
      paint();
    }, () => { if (inner.isConnected) { issuePanelState.unavailable = true; paint(); } });
  };

  const refresh = () => {
    PDC.api('/api/issue/workflows').then((j) => {
      if (!inner.isConnected) return;
      if (j && j.ok) {
        issuePanelState.tasks = j.tasks || [];
        issuePanelState.unavailable = false;
        issuePanelState.loaded = true;
        if (issuePanelState.id) load();
        else paint();
      } else if (j && (j._status === 404 || j._status === 501)) {
        issuePanelState.unavailable = true;
        paint();
      } else {
        issuePanelState.notice = (j && j.detail) || t('gui.issue.list_failed', 'Could not list workflow tasks.');
        paint();
      }
    }, () => {
      if (inner.isConnected) {
        issuePanelState.unavailable = true;
        paint();
      }
    });
  };

  const act = (id, path, payload) => {
    PDC.api(path, payload).then((j) => {
      if (j && (j.stale || j._status === 409)) {
        issuePanelState.stale = t('gui.issue.stale_msg',
          'Approval refused: the task moved on (stale revision/head SHA). The task was reloaded \u2014 re-check the values and try again.')
          + (j.detail ? '\n' + j.detail : '');
        load();
        return;
      }
      if (!j || !j.ok) {
        PDC.toast((j && (j.detail || j.error)) || t('gui.issue.action_failed', 'Action failed.'), true);
        if (id) load();
        else refresh();
        return;
      }
      if (j.task) {
        issuePanelState.task = j.task;
        issuePanelState.id = String(issuePanelField(j.task, 'id', 'task_id') || issuePanelState.id);
        issuePanelState.notice = '';
        issuePanelState.loaded = false;
        refresh();
      } else refresh();
    }, () => {
      issuePanelState.unavailable = true;
      paint();
    });
  };

  inner.appendChild(h('div', { class: 'tip', text: t('gui.issue.loading', 'Loading issue workflows\u2026') }));
  if (issuePanelState.open) refresh();
  return box;
}


// ---- WP-9902: side-by-side isolated attempt comparison ----------------------
// Tucked inside the Git / Power Options drawer (zero default-screen clutter),
// exactly like the Issue-to-PR panel above it. The combined maximum spend is
// ALWAYS previewed and acknowledged before dispatch; winner selection and
// separately-verified integration never touch history, user edits or the
// original budget boundary. Defensive while the backend slice lands: a
// missing route renders an honest note instead of breaking the dialog.
const compareState = {
  open: false, loaded: false, unavailable: false, busy: false,
  prompt: '', attempts: 2, preview: null, ceilingAck: false,
  run: null, notice: '', error: '',
};

function compareField(obj, ...names) {
  for (let i = 0; i < names.length; i += 1) {
    const v = obj ? obj[names[i]] : undefined;
    if (v !== undefined && v !== null && v !== '') return v;
  }
  return '';
}

function compareList(obj, ...names) {
  for (let i = 0; i < names.length; i += 1) {
    const v = obj ? obj[names[i]] : undefined;
    if (Array.isArray(v)) return v;
  }
  return [];
}

function compareMoney(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v == null ? '' : v);
  return '$' + (n >= 0.1 || n === 0 ? n.toFixed(2) : String(+n.toFixed(6)));
}

function attemptComparePanel() {
  const t = (key, fallback) => PDC.t(key, null, fallback);
  const box = h('details', { class: 'cmp-panel' });
  box.open = !!compareState.open;
  box.addEventListener('toggle', () => {
    compareState.open = box.open;
    if (box.open && !compareState.loaded && !compareState.busy) refresh();
  });
  box.appendChild(h('summary', { class: 'cmp-summary' },
    h('span', { class: 'issue-pr-caret', 'aria-hidden': 'true', text: '\u25B8' }),
    h('b', { text: t('gui.compare.title', 'Compare attempts') }),
    h('span', { class: 'muted small-text', text: t('gui.compare.subtitle',
      'isolated runs · cost shown before dispatch') })));
  const inner = h('div', { class: 'cmp-body' });
  box.appendChild(inner);

  const post = (path, payload, onDone) => {
    if (compareState.busy) return;
    compareState.busy = true;
    compareState.error = '';
    paint();
    PDC.api(path, payload).then((j) => {
      compareState.busy = false;
      if (j && j._status === 404) {
        compareState.unavailable = true;
        paint();
        return;
      }
      if (!j || !j.ok) {
        compareState.error = String((j && (j.detail || j.error))
          || t('gui.compare.failed', 'The attempt-compare request failed.'));
        paint();
        return;
      }
      if (typeof onDone === 'function') onDone(j);
    }, () => {
      compareState.busy = false;
      compareState.error = t('gui.compare.failed', 'The attempt-compare request failed.');
      paint();
    });
  };

  const applyRun = (j) => {
    const run = (j.comparison && typeof j.comparison === 'object') ? j.comparison
      : ((j.run && typeof j.run === 'object') ? j.run : j);
    const selectedId = String(compareField(run, 'selected_attempt_id',
      'selected_attempt', 'winner_attempt_id') || '');
    compareState.run = {
      run_id: String(compareField(run, 'run_id', 'id', 'comparison_id') || ''),
      status: String(compareField(run, 'status', 'state') || ''),
      attempts: compareList(run, 'attempts', 'results', 'columns').map((a) => ({
        id: String(compareField(a, 'attempt_id', 'id', 'name') || ''),
        label: String(compareField(a, 'label', 'profile', 'model', 'name')
          || compareField(a, 'attempt_id', 'id') || '?'),
        model: String(compareField(a, 'model', 'profile') || ''),
        cost: compareField(a, 'cost', 'cost_usd', 'spend', 'total_cost'),
        tests: compareField(a, 'tests', 'test_results', 'tests_summary'),
        interventions: Number(compareField(a, 'interventions', 'intervention_count', 'nudges') || 0),
        history: compareField(a, 'history', 'turns', 'steps', 'history_len'),
        status: String(compareField(a, 'status', 'state') || ''),
        winner: !!(a.winner || a.selected || a.is_winner
          || (selectedId && String(compareField(a, 'attempt_id', 'id') || '') === selectedId)),
      })),
    };
    compareState.notice = String(j.detail || '');
  };

  const preview = () => {
    compareState.ceilingAck = false;
    post('/api/attempt-compare/preview', {
      prompt: compareState.prompt, attempts: Number(compareState.attempts) || 2,
    }, (j) => {
      const p = (j.preview && typeof j.preview === 'object') ? j.preview : j;
      compareState.preview = {
        max_spend: compareField(p, 'max_spend', 'combined_max_spend',
          'combined_max_spend_usd', 'combined_max_spend_ceiling_usd',
          'ceiling', 'total_max'),
        per_attempt: compareField(p, 'per_attempt', 'per_attempt_max',
          'max_per_attempt', 'per_attempt_max_cost_usd'),
        currency: String(compareField(p, 'currency') || 'USD'),
        token: String(compareField(p, 'preview_token', 'token') || ''),
        attempts: Number(compareField(p, 'attempt_count', 'n', 'count')
          || compareState.attempts),
      };
      compareState.loaded = true;
      paint();
    });
  };

  const dispatch = () => {
    const p = compareState.preview || {};
    post('/api/attempt-compare/dispatch', {
      prompt: compareState.prompt, attempts: Number(compareState.attempts) || 2,
      confirmed: true, ceiling_ack: true, preview_token: p.token || '',
    }, (j) => {
      applyRun(j);
      compareState.preview = null;
      compareState.ceilingAck = false;
      paint();
    });
  };

  const act = (path, payload) => post(path, payload, (j) => {
    applyRun(j.run && typeof j.run === 'object'
      ? j : Object.assign({}, compareState.run, { run_id: payload.run_id }));
    const refresh = () => PDC.api('/api/attempt-compare/status?run_id='
      + encodeURIComponent(payload.run_id || '')).then((s) => {
      if (s && s.ok) applyRun(s);
      paint();
    }, () => paint());
    refresh();
  });

  const paint = () => {
    clear(inner);
    const t2 = (key, fallback) => PDC.t(key, null, fallback);
    if (compareState.notice) {
      inner.appendChild(h('div', { class: 'note-box small-text issue-pr-notice', text: compareState.notice }));
    }
    if (compareState.error) {
      inner.appendChild(h('div', { class: 'note-box err small-text', text: compareState.error }));
    }
    if (compareState.unavailable) {
      inner.appendChild(h('div', { class: 'muted small-text', text: t2('gui.compare.unavailable',
        'Attempt comparison backend is not available in this build yet (routes missing).') }));
      return;
    }
    // Config row
    const promptIn = h('textarea', {
      class: 'cmp-prompt grow', rows: 2, spellcheck: 'false',
      placeholder: t2('gui.compare.prompt_ph', 'Prompt to run on each isolated attempt'),
    });
    promptIn.value = compareState.prompt;
    promptIn.addEventListener('input', () => { compareState.prompt = promptIn.value; });
    const nSel = h('select', { class: 'cmp-attempts', 'aria-label': t2('gui.compare.attempts', 'Attempts') });
    [2, 3, 4].forEach((n) => nSel.appendChild(h('option', {
      value: String(n), text: String(n), selected: Number(compareState.attempts) === n })));
    nSel.addEventListener('change', () => { compareState.attempts = Number(nSel.value) || 2; });
    inner.appendChild(h('div', { class: 'cmp-row' }, promptIn));
    inner.appendChild(h('div', { class: 'row cmp-row' },
      h('label', { class: 'chk cmp-attempts-label' },
        t2('gui.compare.attempts', 'Attempts') + ' ', nSel),
      h('button', { class: 'small', disabled: compareState.busy, text: t2('gui.compare.preview', 'Preview max spend'),
        onclick: () => { compareState.prompt = promptIn.value; preview(); } })));
    if (compareState.busy) {
      inner.appendChild(h('div', { class: 'muted small-text', text: t2('gui.compare.busy', 'Working…') }));
    }
    // Spend ceiling before dispatch: explicit and acknowledged.
    if (compareState.preview) {
      const p = compareState.preview;
      const ceiling = compareMoney(p.max_spend);
      const ack = h('input', { type: 'checkbox' });
      ack.checked = !!compareState.ceilingAck;
      ack.addEventListener('change', () => { compareState.ceilingAck = ack.checked; paint(); });
      inner.appendChild(h('div', { class: 'cmp-ceiling', role: 'note' },
        h('b', { text: t2('gui.compare.ceiling', 'Combined maximum spend') + ': ' + ceiling }),
        p.per_attempt ? h('span', { class: 'muted small-text', text: ' (' + t2('gui.compare.per_attempt', 'per attempt') + ' ' + compareMoney(p.per_attempt) + ')' }) : null,
        h('label', { class: 'chk cmp-ack' }, ack, ' ' + t2('gui.compare.ack', 'I accept this ceiling'))));
      inner.appendChild(h('div', { class: 'row cmp-row' },
        h('button', { class: 'small primary', disabled: !compareState.ceilingAck || compareState.busy,
          text: t2('gui.compare.dispatch', 'Dispatch attempts'),
          title: t2('gui.compare.dispatch_title', 'Runs isolated attempts up to the acknowledged ceiling; nothing dispatches without it'),
          onclick: () => dispatch() })));
    }
    // Side-by-side result columns.
    const run = compareState.run;
    if (run && run.attempts.length) {
      inner.appendChild(h('div', { class: 'small-text muted cmp-run-id',
        text: (run.run_id ? run.run_id + ' · ' : '') + (run.status || '') }));
      const grid = h('div', { class: 'cmp-grid' });
      run.attempts.forEach((a) => {
        const col = h('div', { class: 'cmp-col' + (a.winner ? ' cmp-winner' : '') });
        col.appendChild(h('div', { class: 'cmp-col-head' },
          h('b', { text: a.label }),
          a.winner ? h('span', { class: 'sess-pill', text: t2('gui.compare.winner', 'winner') }) : null));
        col.appendChild(h('div', { class: 'cmp-col-meta small-text' },
          (a.model ? a.model + ' · ' : '')
          + t2('gui.compare.cost', 'cost') + ' ' + compareMoney(a.cost)
          + ' · ' + t2('gui.compare.interventions', 'interventions') + ' ' + a.interventions
          + (a.history !== '' && a.history !== null && a.history !== undefined
            ? ' · ' + t2('gui.compare.history', 'history') + ' ' + a.history : '')
          + (a.status ? ' · ' + a.status : '')));
        const tests = a.tests && typeof a.tests === 'object' ? a.tests : null;
        const testSummary = tests ? (compareField(tests, 'summary',
          'detail') || (String(compareField(tests, 'passed') || '0') + ' passed / '
            + String(compareField(tests, 'failed') || '0') + ' failed')) : '';
        col.appendChild(h('div', { class: 'cmp-col-tests small-text', text: tests
          ? (t2('gui.compare.tests', 'tests') + ': ' + testSummary)
          : (typeof a.tests === 'string' && a.tests ? a.tests : t2('gui.compare.no_tests', 'no test results yet')) }));
        col.appendChild(h('div', { class: 'row cmp-row' },
          h('button', { class: 'small', disabled: compareState.busy,
            text: t2('gui.compare.select_winner', 'Select winner'),
            onclick: () => act('/api/attempt-compare/select',
              { run_id: run.run_id, attempt_id: a.id }) }),
          h('button', { class: 'ghost small', disabled: compareState.busy,
            title: t2('gui.compare.integrate_title', 'Request a separately verified integration; history and edits are preserved'),
            text: t2('gui.compare.integrate', 'Verified integrate'),
            onclick: () => act('/api/attempt-compare/integrate',
              { run_id: run.run_id, attempt_id: a.id, verified: true }) })));
        grid.appendChild(col);
      });
      inner.appendChild(grid);
      inner.appendChild(h('div', { class: 'muted small-text', text: t2('gui.compare.history_note',
        'Selecting a winner or requesting integration never discards the other attempts, your edits, or budget history.') }));
    }
  };

  inner.appendChild(h('div', { class: 'tip', text: t('gui.compare.loading', 'Compare attempts loads on open…') }));
  if (compareState.open) { compareState.loaded = true; paint(); }
  return box;
}


// WP-9906B: read-only Git depth panel — commit signing status, submodule list
// and Git LFS availability, served by GET /api/git/depth (each section
// degrades independently; a missing/empty section renders no row).
function gitDepthPanel(depth) {
  if (!depth || typeof depth !== 'object') return null;
  const lines = [];
  const signing = depth.signing;
  if (signing && typeof signing === 'object') {
    if (signing.enabled) {
      lines.push(PDC.t('gui.git.signing_status', { status: signing.format || 'enabled' },
        'commit signing: enabled (' + (signing.format || 'enabled') + ')'
        + (signing.available === false ? ' \u2014 program/key not ready' : '')));
    } else if (signing.available) {
      lines.push(PDC.t('gui.git.signing_available', { format: signing.format },
        'commit signing: configured (' + (signing.format || '') + ') but off'));
    }
  }
  const subs = depth.submodules;
  if (Array.isArray(subs) && subs.length) {
    const names = subs.slice(0, 3).map((x) => (typeof x === 'string'
      ? x : String((x && (x.path || x.name)) || ''))).filter(Boolean);
    const dirty = subs.filter((x) => x && typeof x === 'object'
      && x.initialized === false).length;
    lines.push(PDC.t('gui.git.submodules', { count: subs.length, names: names.join(', ') },
      'submodules: ' + subs.length
        + (names.length ? ' (' + names.join(', ') + ')' : '')
        + (dirty ? ' \u00B7 ' + dirty + ' uninitialized' : '')));
  }
  const lfs = depth.lfs;
  if (lfs && typeof lfs === 'object') {
    lines.push(lfs.available
      ? PDC.t('gui.git.lfs_on', { version: lfs.version || '', count: lfs.pointer_files || 0 },
          'Git LFS: detected' + (lfs.version ? ' (' + lfs.version + ')' : '')
            + (lfs.pointer_files ? ' \u00B7 ' + lfs.pointer_files + ' pointer file(s)' : ''))
      : PDC.t('gui.git.lfs_off', null, 'Git LFS: not installed'));
  }
  if (!lines.length) return null;
  return h('div', { class: 'muted small-text', style: 'margin:2px 0 6px' },
    lines.map((l) => h('div', { text: l })));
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
  const draftPr = h('input', { type: 'checkbox', id: 'gitDraftPr' });
  // WP-9906B: DCO sign-off and commit-signing selection for local commits.
  const signoff = h('input', { type: 'checkbox', id: 'gitSignoff' });
  const signing = h('select', { class: 'cp-name', style: 'max-width:11em' },
    h('option', { value: '', text: PDC.t('gui.git.signing_none', null, 'Signing: none') }),
    h('option', { value: 'gpg', text: PDC.t('gui.git.signing_gpg', null, 'Signing: GPG') }),
    h('option', { value: 'ssh', text: PDC.t('gui.git.signing_ssh', null, 'Signing: SSH') }));
  const banner = h('div', { class: 'note-box err', style: 'display:none' });
  let status = null;
  let previewTree = null;
  let previewBranch = null;
  let driftWarning = '';
  let busy = false;
  let prBusy = false;
  let notGit = false;
  let initBusy = false;
  // WP-9906B: read-only Git depth payload (signing / submodules / LFS).
  let depth = null;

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
    notGit = false;
    status = j;
    if (j.staged_tree) previewTree = j.staged_tree;
    if (typeof j.branch === 'string') previewBranch = j.branch;
    showBanner(j.findings);
    render();
    return true;
  };

  const statusUrl = () => '/api/git/status' + (stageAll.checked ? '?stage_all=1' : '');

  // WP-9906B: fetch the read-only Git depth payload (signing, submodules,
  // LFS) once per dialog open; failures simply leave the panel hidden.
  const loadDepth = () => PDC.api('/api/git/depth').then((j) => {
    if (j && j.ok) {
      depth = j;
      render();
    }
    return j;
  }, () => null);

  const reload = (opts) => PDC.api(statusUrl()).then((j) => {
    if (j) {
      const detail = String(j.detail || '');
      if (j.not_git || j.is_git === false
          || (!j.ok && /not a git repository|not a git work tree/i.test(detail))) {
        notGit = true;
        status = null;
        previewTree = null;
        previewBranch = null;
        driftWarning = '';
        render();
        return false;
      }
    }
    if (j && !j.ok) {
      const detail = String(j.detail || '');
      PDC.toast(detail || 'Git command failed.', true);
      return false;
    }
    if (j && j.ok) {
      notGit = false;
      if (!(opts && opts.keepDrift)) driftWarning = '';
      if (opts && Object.prototype.hasOwnProperty.call(opts, 'tree')) previewTree = opts.tree;
      else previewTree = j.staged_tree || null;
      if (opts && Object.prototype.hasOwnProperty.call(opts, 'branch')) previewBranch = opts.branch;
      else previewBranch = typeof j.branch === 'string' ? j.branch : null;
    }
    return apply(j);
  },
    () => {
      clear(body);
      body.appendChild(h('div', { class: 'note-box err',
        text: 'Could not read git status for this project.' }));
    });

  const post = (path, payload, clearMessage) => {
    if (busy) return;
    busy = true;
    const bodyPayload = Object.assign({}, payload, {
      stage_all: !!stageAll.checked,
    });
    PDC.api(path, bodyPayload).then((j) => {
      busy = false;
      if (j && j.ok) {
        driftWarning = '';
        previewTree = j.staged_tree || null;
        previewBranch = typeof j.branch === 'string' ? j.branch : null;
        if (clearMessage) msg.value = '';
      }
      apply(j);
    }, () => {
      busy = false;
      PDC.toast('Git command failed.', true);
    });
  };

  stageAll.addEventListener('change', () => {
    if (notGit) return;
    if (busy) return;
    driftWarning = '';
    reload();
  });

  const doCommit = (allowSecrets) => {
    if (busy) return;
    const message = String(msg.value || '').trim();
    // W030: bind approval to canonical (branch, staged_tree); the dead
    // expected_staged_tree / expected_branch duplicate fields are removed.
    const payload = {
      message: message,
      allow_secrets: !!allowSecrets,
      stage_all: !!stageAll.checked,
      signoff: !!signoff.checked,
      signing: String(signing.value || '') || null,
      staged_tree: previewTree,
      branch: previewBranch,
    };
    busy = true;
    PDC.api('/api/git/commit', payload).then((j) => {
      busy = false;
      if (j && j.ok) {
        driftWarning = '';
        previewTree = j.staged_tree || null;
        previewBranch = typeof j.branch === 'string' ? j.branch : previewBranch;
        msg.value = '';
        PDC.toast('Committed ' + String(j.commit || '').slice(0, 12) + ' \u2014 nothing was pushed.');
        apply(j);
        return;
      }
      if (j && (j._status === 409 || j.stale)) {
        const es = PDC.lang === 'es';
        const fallbackDrift = es
          ? 'Los archivos preparados cambiaron desde la vista previa. Revisa los archivos preparados y hallazgos actualizados abajo y vuelve a confirmar Commit.'
          : 'Staged files changed since preview. Review the refreshed staged files and findings below, then confirm Commit again.';
        driftWarning = (j.detail ? j.detail + ' ' : '') + fallbackDrift;
        const nextTree = (stageAll.checked ? (j.projected_tree || j.staged_tree) : j.staged_tree) || null;
        const nextBranch = typeof j.branch === 'string' ? j.branch : previewBranch;
        previewTree = nextTree;
        previewBranch = nextBranch;
        if (status) {
          status.findings = j.findings || status.findings || [];
          status.has_secrets = !!j.has_secrets;
          if (typeof j.branch === 'string') status.branch = j.branch;
        }
        render();
        showBanner(j.findings);
        PDC.toast(j.detail || fallbackDrift, true);
        reload({ keepDrift: true, tree: nextTree, branch: nextBranch });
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
    PDC.api('/api/git/commit', { draft_only: true, stage_all: !!stageAll.checked }).then((j) => {
      busy = false;
      if (!j || !j.ok) {
        PDC.toast((j && j.detail) || 'Could not draft a commit message.', true);
        return;
      }
      driftWarning = '';
      previewTree = j.staged_tree || null;
      previewBranch = typeof j.branch === 'string' ? j.branch : previewBranch;
      msg.value = j.message || '';
      if (status) {
        status.findings = j.findings || [];
        status.has_secrets = !!j.has_secrets;
        if (typeof j.branch === 'string') status.branch = j.branch;
      }
      render();
      showBanner(j.findings);
      PDC.toast('Draft message ready \u2014 review it before committing.');
    }, () => {
      busy = false;
      PDC.toast('Could not draft a commit message.', true);
    });
  };

  const openPullRequest = () => {
    if (busy || prBusy) return;
    prBusy = true;
    const wantDraft = !!draftPr.checked;
    const draftPayload = wantDraft ? { base: 'main', draft: true }
      : { base: 'main', draft: false };
    PDC.api('/api/git/pr/draft', draftPayload).then((d) => {
      if (!d || !d.ok) {
        prBusy = false;
        PDC.toast((d && d.detail) || 'Could not draft the pull request.', true);
        return;
      }
      PDC.confirm(
        (wantDraft ? 'Open DRAFT pull request' : 'Open pull request')
          + ' "' + (d.title || '') + '" from ' + (d.branch || '') + '?\n\n'
          + (d.body || ''),
        wantDraft ? 'Open Draft PR' : 'Open PR'
      ).then((ok) => {
        if (!ok) { prBusy = false; return; }
        return PDC.api('/api/git/pr/create', Object.assign({
          base: d.base || 'main', title: d.title || '', body: d.body || '',
        }, wantDraft ? { draft: true } : { draft: false })).then((j) => {
          prBusy = false;
          if (!j || !j.ok) {
            PDC.toast((j && j.detail) || 'Could not open the pull request.', true);
            return;
          }
          PDC.toast((wantDraft ? 'Draft PR created' : 'PR created')
            + (j.url ? ': ' + j.url : ''));
        }, () => {
          prBusy = false;
          PDC.toast('Could not open the pull request.', true);
        });
      }, () => { prBusy = false; });
    }, () => {
      prBusy = false;
      PDC.toast('Could not draft the pull request.', true);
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
    if (notGit) {
      const es = PDC.lang === 'es';
      body.appendChild(h('div', { class: 'note-box', id: 'gitNotRepoState' },
        h('b', { text: es ? 'No es un repositorio Git' : 'Not a Git repository' }),
        h('div', { class: 'muted small-text', style: 'margin-top:4px',
          text: es
            ? 'Esta carpeta todavía no tiene Git. Inicialízalo para preparar archivos, revisar secretos y hacer commits locales.'
            : 'This folder is not under Git yet. Initialize a local repository to stage files, scan for secrets and commit locally.' })));
      body.appendChild(h('div', { class: 'row', style: 'margin-top:8px' },
        h('button', { class: 'small primary', id: 'gitInitBtn',
          disabled: initBusy,
          text: initBusy
            ? (es ? 'Inicializando\u2026' : 'Initializing\u2026')
            : (es ? 'Inicializar Git' : 'Initialize Git repository'),
          onclick: () => {
            if (initBusy) return;
            initBusy = true;
            render();
            PDC.api('/api/git/init', {}).then((j) => {
              initBusy = false;
              if (!j || !j.ok) {
                PDC.toast((j && j.detail) || 'Could not initialize Git repository.', true);
                render();
                return;
              }
              if (!(typeof j.branch === 'string')) previewBranch = null;
              apply(j);
              PDC.toast(es ? 'Repositorio Git inicializado.' : 'Git repository initialized.');
            }, () => {
              initBusy = false;
              PDC.toast('Could not initialize Git repository.', true);
              render();
            });
          } })));
      return;
    }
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
    // WP-9906B: read-only Git depth status (commit signing, submodules, LFS).
    // Rendered only when the /api/git/depth payload is loaded; until then
    // (or when the repo reports none of it) nothing extra is rendered.
    const depthPanel = gitDepthPanel(depth);
    if (depthPanel) body.appendChild(depthPanel);
    if (driftWarning) {
      body.appendChild(h('div', {
        class: 'note-box err',
        id: 'gitDriftBanner',
        role: 'alert',
        text: driftWarning,
      }));
    }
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
    const commitLabel = driftWarning
      ? PDC.t('gui.git.confirm_commit', null,
          PDC.lang === 'es' ? 'Confirmar y hacer commit' : 'Confirm & Commit')
      : PDC.picardText('Commit');
    const tools = h('div', { class: 'row', style: 'margin-top:6px' },
      h('label', { class: 'chk' }, stageAll, 'stage all'),
      h('label', { class: 'chk', title: PDC.t('gui.git.signoff_title', null,
          'Add a Signed-off-by trailer (DCO) to the commit message') },
        signoff, ' ' + PDC.t('gui.git.signoff', null, 'Sign off (DCO)')),
      signing,
      h('button', { class: 'small', id: 'gitDraftBtn', text: 'Draft message', onclick: draft }),
      h('button', { class: 'small primary', id: 'gitCommitBtn', text: commitLabel,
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
    const prBox = h('div', { class: 'row', style: 'margin-top:10px;align-items:center' },
      h('label', { class: 'chk' }, draftPr, ' Draft PR'),
      h('button', { class: 'small', id: 'gitCreatePrBtn', disabled: prBusy,
        text: prBusy ? 'Working\u2026' : 'Draft / Create PR',
        title: 'Explicitly draft and open a pull request with gh (never pushes automatically)',
        onclick: openPullRequest }));
    body.appendChild(prBox);
    // WP-9901B Slice 4B: the revision-bound Issue-to-PR workflow lives in the
    // Git dialog (collapsed by default), never on the default chat screen.
    body.appendChild(issueToPrPanel());
    // WP-9902: side-by-side isolated attempt comparison, same drawer contract
    // (collapsed by default, spend ceiling previewed before any dispatch).
    body.appendChild(attemptComparePanel());
    body.appendChild(h('div', { class: 'tip', style: 'margin-top:10px',
      text: 'Pull requests: `pedacito pr` drafts from the branch diff and opens '
        + 'it with gh. Pedacito never pushes for you.' }));
  }

  render();
  reload();
  loadDepth();
  PDC.modal('Git \u2014 commit & pull request', body,
    [{ label: 'Close' }], { wide: true });
}


function openCheckpointsDialog() {
  const body = h('div', { class: 'cp-dialog' });
  const root = S.status.root;
  const tr = key => PDC.t('gui.tools.' + key);
  const result = h('div', { role: 'status', style: 'white-space:pre-wrap;overflow-wrap:anywhere' });
  async function selectiveUndo(rid, head) {
    const request = { root, head, selective: true, root_task_id: rid };
    const explain = j => {
      const conflicts = (j.conflicts || []).map(c => [c.path, c.code, c.detail].filter(Boolean).join(': '));
      result.textContent = [j.ok ? PDC.t('common.ok') : tr('refused'), j.detail, j.code,
        ...conflicts, j.hint, ...(j.restored || []), ...(j.deleted || [])].filter(Boolean).join('\n');
    };
    try {
      let prompt = tr('lastRun');
      if (rid) {
        const preview = await PDC.api('/api/undo', request);
        if (!preview.ok) { explain(preview); return; }
        prompt = [tr('undoTask'), rid, ...(preview.would_change || [])].join('\n');
      }
      if (!await PDC.confirm(prompt, PDC.t('gui.cp.revert'), true)) return;
      const j = await PDC.api('/api/undo', { ...request, apply: true });
      explain(j);
      if (j.ok) {
        refreshState();
        await fetchCheckpoints();
        selected = S.cp.head_id;
        loadDiff();
      }
    } catch { result.textContent = PDC.t('errors.connection_failed'); }
  }
  let selected = S.cp.head_id || '';
  let against = 'parent';
  let diff = null;
  let cpModal = null;

  const loadDiff = () => {
    if (!selected) { diff = null; renderBody(); return; }
    diff = null;
    renderBody();
    PDC.api('/api/checkpoints/diff?id=' + encodeURIComponent(selected)
      + '&against=' + against + '&summary=1').then((j) => {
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
      text: PDC.t('gui.cp.external_pending', { n: extList.length })
    }));
    extList.forEach((ex) => {
      const actionLabel = ex.action === 'delete'
        ? PDC.t('gui.cp.ext_remove_created')
        : PDC.t('gui.cp.ext_restore_preimage');
      box.appendChild(h('div', { class: 'mono', style: 'margin-top:2px',
        text: actionLabel + ' ' + (ex.target_path || '') }));
    });
    body.appendChild(box);
  }
  function renderBody() {
    clear(body);
    const cp = S.cp.items.find((c) => c.id === selected) || null;
    const extPending = (diff && diff.external_pending) || S.cp.external_pending || [];
    const name = h('input', { type: 'text', class: 'grow cp-name',
      placeholder: PDC.t('gui.cp.name_ph') });
    body.appendChild(h('div', { class: 'cp-tools' },
      name,
      h('button', { class: 'small primary', text: PDC.t('gui.cp.add_btn'), onclick: () => {
        const label = String(name.value || '').trim();
        if (!label) { PDC.toast(PDC.t('gui.cp.name_required'), true); return; }
        PDC.api('/api/checkpoints/create', { label: label }).then((j) => {
          PDC.toast(j.ok ? PDC.t('gui.cp.created', { id: j.checkpoint.id })
            : (j.detail || PDC.t('gui.cp.create_failed')), !j.ok);
          if (j.ok) { selected = j.checkpoint.id; fetchCheckpoints().then(loadDiff); }
        });
      } }),
      h('button', { class: 'small', text: '\u21BB', title: PDC.t('gui.cp.reload_title'),
        onclick: () => fetchCheckpoints().then(loadDiff) })));
    if (!S.cp.items.length) {
      body.appendChild(h('div', { class: 'tip', text: PDC.t('gui.cp.empty') }));
      if (extPending.length) {
        renderExternalPreview(extPending);
        body.appendChild(h('div', { class: 'cp-actions' },
          h('button', { class: 'small danger', text: '\u21BA ' + PDC.t('gui.cp.revert_external'),
            onclick: () => {
              PDC.confirm(PDC.t('gui.cp.revert_external_confirm', { n: extPending.length }),
                PDC.t('gui.cp.revert'), true)
                .then((ok) => { if (ok) restoreCheckpoint('__external__', null).then(renderBody); });
            } })));
      }
      return;
    }
    if (!selected || !S.cp.items.some((c) => c.id === selected)) {
      selected = S.cp.head_id || S.cp.items[S.cp.items.length - 1].id;
    }
    const head = S.cp.head_id;
    body.append(h('div', { class: 'cp-actions', style: 'flex-wrap:wrap' },
      h('button', { text: tr('lastRun'), onclick: () => selectiveUndo('', head) }),
      cp?.root_task_id ? h('button', { text: tr('undoTask') + ': ' + cp.root_task_id,
        onclick: () => selectiveUndo(cp.root_task_id, head) }) : null), result);
    const list = h('div', { class: 'cp-list' });
    S.cp.items.forEach((item) => {
      const node = h('button', {
        class: 'cp-node' + (item.id === selected ? ' on' : ''),
        title: item.id,
        onclick: () => pick(item),
      });
      node.appendChild(h('span', { class: 'cp-mark', text: item.head ? '\u25CF' : (item.parent_id ? '\u25CB' : '\u25C7') }));
      node.appendChild(h('span', { class: 'cp-id mono', text: item.id }));
      const mode = item.mode || 'task';
      node.appendChild(h('span', { class: 'tag',
        text: PDC.t('gui.cp.mode.' + mode, null, mode) }));
      node.appendChild(h('span', { class: 'cp-label ellip',
        text: item.label || PDC.t('gui.cp.untitled') }));
      node.appendChild(h('span', { class: 'muted small-text cp-meta',
        text: PDC.t('gui.cp.files_count', { count: (item.files_changed || []).length })
          + ' \u00B7 ' + cpTime(item.timestamp) }));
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
          ? PDC.t('gui.cp.base_parent') : PDC.t('gui.cp.base_workspace'),
        title: PDC.t('gui.cp.toggle_base_title'),
        onclick: () => { against = against === 'parent' ? 'workspace' : 'parent'; diff = null; loadDiff(); } }),
      h('button', { class: 'small danger', text: '\u21BA ' + PDC.t('gui.cp.restore_all'),
        onclick: () => {
          let msg = PDC.t('gui.cp.restore_all_confirm', { id: cp.id });
          if (extPending.length) {
            msg += '\n\n' + PDC.t('gui.cp.restore_all_ext', { n: extPending.length });
          }
          PDC.confirm(msg, PDC.t('common.restore'), true)
            .then((ok) => { if (ok) restoreCheckpoint(cp.id, null).then(loadDiff); });
        } }),
      h('button', { class: 'small primary', text: '\u2442 ' + PDC.t('gui.cp.branch_here'),
        onclick: () => branchFromCheckpoint(cp, () => { if (cpModal) cpModal.close(); }) })));
    renderExternalPreview(extPending);
    if (!diff) {
      body.appendChild(h('div', { class: 'tip', text: PDC.t('gui.cp.loading_diff') }));
      return;
    }
    const files = h('div', { class: 'cp-files' });
    const pre = h('pre', { class: 'cp-diff' });
    const againstWord = against === 'parent'
      ? PDC.t('gui.cp.against_parent')
      : PDC.t('gui.cp.against_workspace');
    const emptyDiffMsg = diff.summary_only
      ? PDC.t('gui.cp.select_file', {
        count: diff.total_files || diff.count || (diff.files || []).length,
      })
      : (diff.diff || PDC.t('gui.cp.no_diff', { against: againstWord }));
    const showFile = (f) => {
      Array.from(files.children).forEach((row) => row.classList.remove('on'));
      if (f && f.row) f.row.classList.add('on');
      if (!f) { pre.textContent = emptyDiffMsg; return; }
      if (f.lazy && !f.diff) {
        pre.textContent = PDC.t('gui.cp.loading_file', { path: f.path });
        PDC.api('/api/checkpoints/diff?id=' + encodeURIComponent(cp.id)
          + '&against=' + against + '&file=' + encodeURIComponent(f.path)).then((j) => {
          if (j && j.ok) {
            f.diff = j.diff || '';
            f.added = j.added || 0;
            f.removed = j.removed || 0;
            f.lazy = false;
            pre.textContent = f.diff || PDC.t('gui.cp.binary_no_diff');
          } else {
            pre.textContent = (j && j.detail) || PDC.t('gui.cp.load_file_failed');
          }
        });
        return;
      }
      pre.textContent = f.diff || PDC.t('gui.cp.binary_no_diff');
    };
    files.appendChild(h('button', { class: 'cp-file-all small',
      text: PDC.t('gui.cp.all_files', { count: (diff.changed_files || []).length }),
      onclick: () => showFile(null) }));
    (diff.files || []).forEach((f) => {
      const row = h('div', { class: 'cp-file' + (f.status === 'deleted' ? ' gone' : ''),
        title: f.path, onclick: () => showFile(f) });
      f.row = row;
      row.appendChild(h('span', { class: 'cp-status ' + f.status,
        text: PDC.t('gui.cp.status.' + f.status, null, f.status) }));
      row.appendChild(h('span', { class: 'cp-path mono ellip', text: f.path }));
      row.appendChild(h('span', { class: 'muted small-text',
        text: '+' + (f.added || 0) + ' / -' + (f.removed || 0) }));
      row.appendChild(h('button', { class: 'small', text: PDC.t('gui.cp.restore_selected'),
        onclick: (e) => {
          e.stopPropagation();
          PDC.confirm(PDC.t('gui.cp.restore_selected_confirm', { path: f.path, id: cp.id }),
            PDC.t('gui.cp.restore_file'), true).then((ok) => {
              if (ok) restoreCheckpoint(cp.id, [f.path]).then(loadDiff);
            });
        } }));
      files.appendChild(row);
    });
    pre.textContent = emptyDiffMsg;
    body.appendChild(files);
    body.appendChild(pre);
  }

  S.cp.head_id = S.cp.head_id || '';
  fetchCheckpoints().then(() => {
    selected = selected || S.cp.head_id
      || (S.cp.items.length ? S.cp.items[S.cp.items.length - 1].id : '');
    loadDiff();
  });
  cpModal = PDC.modal(PDC.t('gui.cp.title'), body,
    [{ label: PDC.t('common.close') }], { wide: true });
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
    const org = PDC.organizeProfiles ? PDC.organizeProfiles(s) : { groups: { local: [], hosted: [], image: [] } };
    const localNames = org.groups.local || [];
    const hostedNames = org.groups.hosted || [];
    const ordered = localNames.concat(hostedNames);
    const models = s.profile_models || {};
    const addOptGroup = (sel, label, list, isHosted) => {
      if (!list.length) return;
      const og = h('optgroup', { label });
      list.forEach((n) => {
        const tag = isHosted ? ' [hosted]' : '';
        og.appendChild(h('option', { value: n,
          text: n + (models[n] ? ' \u00b7 ' + models[n] : '') + tag }));
      });
      sel.appendChild(og);
    };
    [selA, selB].forEach((sel, i) => {
      clear(sel);
      sel.appendChild(h('option', { value: '',
        text: '(active' + (s.profile ? ': ' + s.profile : '') + ')' }));
      addOptGroup(sel, PDC.t('settings.profiles.group.local', null, 'Local'), localNames, false);
      addOptGroup(sel, PDC.t('settings.profiles.group.hosted', null, 'Hosted'), hostedNames, true);
      if (localNames.length > i) sel.value = localNames[i];
      else if (ordered.length > i) sel.value = ordered[i];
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
  const s = String(text == null ? '' : text);
  if (!spans || !spans.length) return [s];
  const cps = Array.from(s);
  const out = [];
  let pos = 0;
  spans.forEach((sp, i) => {
    const a = Math.max(pos, Math.min(cps.length, Number(sp[0]) || 0));
    const b = Math.max(a, Math.min(cps.length, Number(sp[1]) || 0));
    if (a > pos) out.push(cps.slice(pos, a).join(''));
    if (b > a) out.push(html`<mark key=${i}>${cps.slice(a, b).join('')}</mark>`);
    pos = b;
  });
  if (pos < cps.length) out.push(cps.slice(pos).join(''));
  return out;
}


function codeLine(kind, no, cells, show, key) {
  return html`<div key=${key} class=${'l ' + kind} hidden=${!show}>
    <span class="n">${no == null ? '' : String(no)}</span>
    <span class="t" dir="auto" style="unicode-bidi:isolate">${cells}</span>
  </div>`;
}


function uniLine(kind, no, cells, show, key) {   // unified row with +/\u2212 mark
  const pm = kind === 'add' ? '+' : (kind === 'del' ? '\u2212' : '\u00A0');
  return html`<div key=${key} class=${'l u ' + kind} hidden=${!show}>
    <span class="n">${no == null ? '' : String(no)}</span>
    <span class="pm">${pm}</span>
    <span class="t" dir="auto" style="unicode-bidi:isolate">${cells}</span>
  </div>`;
}


function setReviewTab(tab) {
  S.ui.reviewTab = tab;
  emit();
}

function ReviewPane() {
  const tab = S.ui.reviewTab === 'artifacts' ? 'artifacts' : 'diff';
  useEffect(() => {
    const onBeforeUnload = (e) => {
      if (hasUnsavedEditDraft()) {
        e.preventDefault();
        e.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, []);
  return html`
    <div class="review-pane">
      <div class="review-tabs" role="tablist" onKeyDown=${(e) => handleTablistKeyDown(e)}>
        <button role="tab" class=${'small' + (tab === 'diff' ? ' on' : '')}
                aria-selected=${tab === 'diff' ? 'true' : 'false'}
                tabIndex=${tab === 'diff' ? 0 : -1}
                onClick=${() => setReviewTab('diff')}>${PDC.t('gui.review.tab_diff', null, 'Diff')}</button>
        <button role="tab" class=${'small' + (tab === 'artifacts' ? ' on' : '')}
                aria-selected=${tab === 'artifacts' ? 'true' : 'false'}
                tabIndex=${tab === 'artifacts' ? 0 : -1}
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
  const activeDraft = (S.editing && S.ui.editDraft && R && S.ui.editDraft.rid === R.id && S.ui.editDraft.rel === S.diffRel)
    ? S.ui.editDraft.text
    : editDraft;
  useEffect(() => {                       // keep the two panes in step
    const a = oldRef.current, b = newRef.current;
    if (!a || !b) return;
    const sa = () => { if (b.scrollTop !== a.scrollTop) b.scrollTop = a.scrollTop; };
    const sb = () => { if (a.scrollTop !== b.scrollTop) a.scrollTop = b.scrollTop; };
    a.addEventListener('scroll', sa); b.addEventListener('scroll', sb);
    return () => { a.removeEventListener('scroll', sa); b.removeEventListener('scroll', sb); };
  }, [D, S.diffRel, S.editing]);
  useEffect(() => {                       // fill the editor when entering it without clobbering unsaved draft
    if (!S.editing) return;
    const rid = R ? R.id : '';
    const rel = S.diffRel || '';
    const saved = S.ui.editDraft;
    const hasMatch = !!(saved && saved.rid === rid && saved.rel === rel);
    const next = hasMatch ? saved.text : ((D && D.after) || '');
    if (!hasMatch && D && R) {
      S.ui.editDraft = { rid, rel, baseAfter: D.after || '', text: next };
    }
    setEditDraft(next);
    if (editBox.current && editBox.current.value !== next) editBox.current.value = next;
  }, [S.editing, S.diffRel, R && R.id, D]);
  useEffect(() => {                       // keep textarea synced across split/unified toggle
    if (S.editing && editBox.current && editBox.current.value !== activeDraft) {
      editBox.current.value = activeDraft;
    }
  }, [unified, S.editing, activeDraft]);
  const switchDiffFile = useCallback((rel, editAfter) => {
    if (!R || S.ui.reviewBusy || S.ui.editSaving) return;
    if (rel === S.diffRel) {
      if (editAfter && !S.editing && S.diff) toggleEdit();
      return;
    }
    if (!S.editing) {
      S.editAfterLoad = !!editAfter;
      loadDiffFile(rel);
      return;
    }
    const currentText = editBox.current ? editBox.current.value : activeDraft;
    const baseAfter = (S.ui.editDraft && S.ui.editDraft.rid === R.id && S.ui.editDraft.rel === S.diffRel)
      ? S.ui.editDraft.baseAfter
      : ((D && D.after) || '');
    const dirty = currentText !== baseAfter;
    if (!dirty) {
      S.editing = false;
      S.ui.editDraft = null;
      S.ui.editError = '';
      S.editAfterLoad = !!editAfter;
      loadDiffFile(rel);
      return;
    }
    const fromRel = S.diffRel;
    PDC.modal('Unsaved changes',
      h('p', { style: 'margin:0', text: 'Save your edits to ' + fromRel + ' before switching to ' + rel + '?' }),
      [
        { label: PDC.personaLabel('cancel', PDC.t('gui.cancel', null, 'Cancel')), title: PDC.picardTitle(PDC.t('gui.cancel', null, 'Cancel')) || null },
        { label: 'Discard', danger: true, onclick: () => {
          S.editing = false;
          S.ui.editDraft = null;
          S.ui.editError = '';
          S.editAfterLoad = !!editAfter;
          loadDiffFile(rel);
        } },
        { label: 'Save & switch', primary: true, onclick: () => {
          if (S.ui.editSaving) return;
          S.ui.editDraft = { rid: R.id, rel: fromRel, baseAfter: baseAfter, text: currentText };
          S.ui.editSaving = true;
          S.ui.editError = '';
          emit();
          PDC.api('/api/review/rediff', { id: R.id, rel: fromRel, text: currentText }).then((d) => {
            if (d && d._status === 200 && d.ok !== false) {
              S.editing = false;
              S.ui.editDraft = null;
              S.ui.editError = '';
              const item = (S.review && S.review.files || []).find((x) => x.rel === fromRel);
              if (item) { item.added = d.added; item.removed = d.removed; item.edited = true; item.hunks = d.hunks || []; }
              delete S.hsel[fromRel];   // re-segmented: old hunk choices are stale
              reanchorFileComments(R.id, fromRel, d);
              S.editAfterLoad = !!editAfter;
              loadDiffFile(rel);
            } else {
              const detail = (d && d.detail) || PDC.t('gui.diff.edit_save_failed', null,
                PDC.lang === 'es' ? 'No se pudieron guardar los cambios.' : 'Could not save your edits.');
              S.editing = true;
              S.ui.editDraft = { rid: R.id, rel: fromRel, baseAfter: baseAfter, text: currentText };
              S.ui.editError = detail;
              PDC.toast(detail, true);
              if (isAlreadyResolvedResponse(d)) {
                loadReview(true);
                refreshState();
              }
            }
          }).catch((err) => {
            const detail = (err && err.message) || PDC.t('gui.diff.edit_save_failed', null,
              PDC.lang === 'es' ? 'No se pudieron guardar los cambios.' : 'Could not save your edits.');
            S.editing = true;
            S.ui.editDraft = { rid: R.id, rel: fromRel, baseAfter: baseAfter, text: currentText };
            S.ui.editError = detail;
            PDC.toast(detail, true);
          }).finally(() => {
            S.ui.editSaving = false;
            emit();
          });
        } },
      ], { narrow: true });
  }, [R, D, activeDraft]);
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
  const currentFile = R?.files.find((f) => f.rel === S.diffRel);
  const hsel = reviewSelection(R, currentFile);
  const hselSig = JSON.stringify(hsel);
  const preview = useMemo(() => selectedDiff(D, hsel), [D, hselSig]);
  const openHC = S.ui.openHunkComment || null;
  const fileComments = (R && fileCommentList(R.id, S.diffRel)) || [];
  const commentSig = JSON.stringify([openHC, fileComments.map((c) => [c.id, c.hunkIndex, c.stale, c.text, c.revToken])]);
  const allComments = R ? listReviewComments(R.id) : [];
  const staleComments = allComments.filter((c) => c.stale);
  const { oldRows, newRows, uniRows } = useMemo(() => {
    const oldR = [], newR = [], uniR = [];
    const rows = preview?.rows || [];
    const hunks = (D && D.hunks) || [];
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
        const savedRec = R ? getHunkCommentRecord(R.id, S.diffRel, h.index) : null;
        const savedCmt = savedRec ? savedRec.text : '';
        const reanchoredNote = (savedRec && savedRec.originalHunkIndex !== h.index)
          ? ('Re-anchored from Hunk #' + (savedRec.originalHunkIndex + 1))
          : '';
        const isEditingCmt = !!(pending && openHC && openHC.rel === S.diffRel && openHC.hunk === h.index);
        const toggleCmt = () => {
          if (isEditingCmt) S.ui.openHunkComment = null;
          else S.ui.openHunkComment = { rel: S.diffRel, hunk: h.index };
          emit();
        };
        const mkH = (off) => html`<div key=${key + off} class=${'hunk-head' + (!hOn ? ' off' : '')}
                                       data-hunk=${h.index} data-pane=${off}>
          ${canSelect ? html`<input type="checkbox" class="hunk-chk" data-hunk=${h.index}
            checked=${hOn} disabled=${!!S.ui.reviewBusy || S.editing}
            aria-label=${PDC.t('gui.diff.hunk', { n: h.index + 1 }, 'Hunk ' + (h.index + 1))}
            title=${PDC.t('gui.diff.hunk_title', null, 'accept this hunk only')}
            onChange=${(e) => toggleHunk(S.diffRel, h.index, e.target.checked)} />` : null}
          <span>${PDC.t('gui.diff.hunk', { n: h.index + 1 }, 'Hunk ' + (h.index + 1))}</span>
          <span class="hunk-range">${range}</span>
          ${pending && off !== 'a' ? html`
            <button type="button" class=${'ghost small hunk-cmt-btn' + (savedCmt.trim() ? ' has' : '')}
                    data-hunk=${h.index}
                    title=${reanchoredNote || PDC.t('gui.diff.hunk_comment_title', null, 'Add inline review comment for this hunk')}
                    onClick=${toggleCmt}>
              ${savedCmt.trim()
                ? '\uD83D\uDCAC ' + PDC.t('gui.diff.edit_comment', null, 'Comment')
                : '+ ' + PDC.t('gui.diff.add_comment', null, 'Comment')}
            </button>` : null}
          ${hOn ? html`<span class="tally"><span class="a">+${h.added}</span> <span class="r">\u2212${h.removed}</span></span>`
            : html`<span class="tally">Excluded</span>`}
        </div>`;
        oldR.push(mkH('a')); newR.push(mkH('b')); uniR.push(mkH('u'));
        if (pending && (isEditingCmt || savedCmt.trim())) {
          const mkCmtBox = (off) => html`<div key=${key + 'cmt' + off} class="hunk-cmt-box" data-hunk=${h.index}>
            ${isEditingCmt ? html`
              <textarea rows="2" class="hunk-cmt-input" dir="auto"
                        placeholder=${PDC.t('gui.diff.hunk_comment_ph', null, 'Describe the revision you want for this hunk\u2026')}
                        value=${savedCmt}
                        onInput=${(e) => setHunkComment(R.id, S.diffRel, h.index, e.target.value, D)}></textarea>
              <div class="row" style="gap:6px;justify-content:flex-end;margin-top:4px">
                <button type="button" class="small" onClick=${() => { setHunkComment(R.id, S.diffRel, h.index, '', D); S.ui.openHunkComment = null; emit(); }}>
                  ${PDC.t('gui.clear', null, 'Clear')}</button>
                <button type="button" class="small primary" onClick=${() => { S.ui.openHunkComment = null; emit(); }}>
                  ${PDC.t('common.done', null, 'Done')}</button>
              </div>`
            : html`<div class="hunk-cmt-preview" title=${reanchoredNote || ''} onClick=${toggleCmt}>
                <span class="tag">${PDC.t('gui.diff.comment_tag', null, 'Note')}</span>
                <span dir="auto" style="unicode-bidi:isolate">${savedCmt}</span>
              </div>`}
          </div>`;
          newR.push(mkCmtBox('b'));
          uniR.push(mkCmtBox('u'));
        }
      }
      if (r[0] === 'omit') return;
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
  }, [preview, S.diffRel, foldSig, canSelect, commentSig, S.ui.reviewBusy, S.editing]);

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
  const partial = editable.some((f) => S.sel[f.rel] !== false && hselOf(f.rel) !== null);
  const acceptLabel = partial ? 'Accept selection' : !R.partial_ok || nSel === editable.length
    ? (editable.length > 1 ? PDC.t('gui.diff.accept_all', null, 'Accept all') : PDC.t('gui.diff.accept', null, 'Accept'))
    : PDC.t('gui.diff.accept_n_of_m', { n: nSel, m: editable.length }, 'Accept ' + nSel + ' of ' + editable.length);
  const partialHunkSummary = (() => {
    let acc = 0, tot = 0, anyPartial = false;
    editable.forEach((f) => {
      const hs = f.hunks || [];
      if (!hs.length) return;
      const sel = reviewSelection(R, f);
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
  const copyTargetText = () => {
    if (!D) return;
    const txt = S.editing ? (editBox.current ? editBox.current.value : activeDraft) : preview.after;
    copyText(String(txt || ''));
  };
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
          <button type="button" class="small ghost" id="diffPopoutBtn"
                  title=${PDC.t('gui.popout.diff', null, 'Pop out Diff Review')}
                  onClick=${() => PDC.popout('diff', 'Diff Review')}>\u2B08</button>
          ${pending ? html`
            <button class="small" id="editBtn" hidden=${!R.partial_ok || currentFile?.source} disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving}
                    title=${PDC.t('gui.diff.edit_title', null, 'edit the proposed code for the selected file by hand before accepting')}
                    onClick=${toggleEdit}>${S.ui.editSaving
                      ? PDC.t('gui.diff.saving', null, PDC.lang === 'es' ? 'Guardando\u2026' : 'Saving\u2026')
                      : (S.editing ? '\u2716 ' + PDC.t('gui.diff.show_diff', null, 'Show diff') : '\u270E ' + PDC.t('gui.diff.edit_proposed', null, 'Edit proposed'))}</button>
            <button class="small" id="reloadReviewBtn" disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving}
                    title=${PDC.t('gui.diff.reload_title', null, 'recompute diffs against current files on disk')}
                    onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>
            ${allComments.length ? html`
              <button class="small" id="requestRevisionBtn" disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving}
                      data-stale-count=${staleComments.length}
                      title=${PDC.t('gui.diff.request_revision_title', null, 'Reject this patch and send your inline hunk comments for a targeted revision')}
                      onClick=${requestRevision}>
                \u270E ${PDC.t('gui.diff.request_revision', { count: allComments.length }, 'Request Revision (' + allComments.length + ')')}
                ${staleComments.length ? html` <span class="tag" style="margin-left:4px;color:var(--warning)">${staleComments.length} ${PDC.t('gui.diff.stale_tag', null, PDC.lang === 'es' ? 'desact.' : 'stale')}</span>` : null}
              </button>` : null}
            <button class="small danger" id="rejectReviewBtn" disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving}
                    onClick=${() => decide('reject')}>${R.files.length > 1 ? PDC.t('gui.diff.reject_all', null, 'Reject all') : PDC.t('gui.diff.reject', null, 'Reject')}</button>
            <button class="small primary" id="acceptReviewBtn" disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving || nSel === 0}
                    title=${PDC.picardTitle(acceptLabel) || null}
                    onClick=${() => decide('apply')}>${S.ui.reviewBusy ? PDC.t('gui.diff.applying', null, 'Applying\u2026') : PDC.picardText(acceptLabel)}</button>` : null}
        </div>
      </div>
      ${pending && S.ui.reviewConflict ? html`
        <div class="review-conflict" id="reviewConflictBanner" role="alert">
          <span>${S.ui.reviewConflict}</span>
          <button class="small primary" disabled=${!!S.ui.reviewBusy} onClick=${reloadReview}>\u21BB ${PDC.t('gui.diff.reload', null, 'Reload / Re-diff')}</button>
        </div>` : null}
      ${pending && S.editing && S.ui.editError ? html`
        <div class="review-conflict" id="editErrorBanner" role="alert" style="border-color:var(--danger);background:color-mix(in srgb, var(--del-bg) 12%, var(--surface))">
          <span>${S.ui.editError}</span>
          <span class="row" style="gap:6px">
            <button type="button" class="small" id="discardEditBtn" disabled=${!!S.ui.editSaving} onClick=${discardEdit}>
              ${PDC.t('gui.diff.discard_edits', null, PDC.lang === 'es' ? 'Descartar cambios' : 'Discard edits')}
            </button>
            <button type="button" class="small primary" id="retryEditSaveBtn" disabled=${!!S.ui.editSaving} onClick=${() => saveEdit()}>
              ${S.ui.editSaving
                ? PDC.t('gui.diff.saving', null, PDC.lang === 'es' ? 'Guardando\u2026' : 'Saving\u2026')
                : ('\u21BB ' + PDC.t('gui.diff.retry', null, PDC.lang === 'es' ? 'Reintentar' : 'Retry'))}
            </button>
          </span>
        </div>` : null}
      ${pending && staleComments.length ? html`
        <div class="review-conflict" id="staleCommentsBanner" data-stale-count=${staleComments.length} role="alert"
             style="flex-direction:column;align-items:stretch;gap:6px">
          <b>${PDC.t('gui.diff.stale_comments_title', { count: staleComments.length },
            PDC.lang === 'es'
              ? 'Comentarios desactualizados (' + staleComments.length + ') \u2014 vuelve a anclar o descarta antes de solicitar revisi\u00f3n:'
              : 'Stale review comments (' + staleComments.length + ') \u2014 re-attach or discard before requesting revision:')}</b>
          ${staleComments.map((sc) => html`
            <div key=${sc.id} class="stale-comment-item" data-stale="true" data-stale-id=${sc.id}
                 style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:4px 6px;border-radius:5px;background:var(--surface)">
              <div style="display:flex;flex-direction:column;gap:2px;min-width:0;flex:1 1 200px">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px">
                  <span class="tag stale-tag" style="color:var(--warning);border-color:var(--warning)">${PDC.t('gui.diff.stale_tag', null, PDC.lang === 'es' ? 'Desactualizado' : 'Stale')}</span>
                  <bdi dir="auto" style="font-family:var(--mono)">${sc.file}</bdi>
                  <span class="muted small-text">${PDC.t('gui.diff.originally_hunk', { n: (sc.original_hunk || 0) + 1 },
                    PDC.lang === 'es' ? 'Originalmente bloque #' + ((sc.original_hunk || 0) + 1) : 'Originally Hunk #' + ((sc.original_hunk || 0) + 1))}</span>
                  ${sc.anchor_preview ? html`<code class="small-text muted" dir="auto">${sc.anchor_preview}</code>` : null}
                </div>
                <div dir="auto" style="font-size:12.5px;white-space:pre-wrap">${sc.text}</div>
              </div>
              <div class="row" style="gap:6px;flex:none">
                ${sc.file === S.diffRel && D && (D.hunks || []).length ? html`
                  <select class="small stale-reattach-sel" value=""
                          aria-label=${PDC.t('gui.diff.reattach_hunk', null, PDC.lang === 'es' ? 'Anclar a bloque' : 'Attach to hunk')}
                          onChange=${(e) => { if (e.target.value !== '') reattachComment(R.id, sc.file, sc.id, Number(e.target.value), D); }}>
                    <option value="">${PDC.t('gui.diff.reattach_hunk', null, PDC.lang === 'es' ? 'Anclar a bloque\u2026' : 'Attach to hunk\u2026')}</option>
                    ${D.hunks.map((hk) => html`
                      <option key=${hk.index} value=${hk.index}>
                        ${PDC.t('gui.diff.hunk', { n: hk.index + 1 }, 'Hunk ' + (hk.index + 1))} (+${hk.added}/-${hk.removed})
                      </option>`)}
                  </select>` : (sc.file !== S.diffRel ? html`
                  <button type="button" class="small" onClick=${() => switchDiffFile(sc.file, false)}>
                    ${PDC.t('gui.diff.view_file', null, PDC.lang === 'es' ? 'Ver archivo' : 'View file')}
                  </button>` : null)}
                <button type="button" class="small danger stale-discard-btn" onClick=${() => discardComment(R.id, sc.file, sc.id)}>
                  ${PDC.t('gui.diff.discard_comment', null, PDC.lang === 'es' ? 'Descartar' : 'Discard')}
                </button>
              </div>
            </div>`)}
        </div>` : null}
      <div id="fileStrip">
        ${R.files.map((f) => html`
          <div key=${f.rel} class=${'fileitem' + (f.rel === S.diffRel ? ' on' : '') + (f.source ? ' source' : '')}
               title=${f.message || ''} onClick=${() => switchDiffFile(f.rel, false)}>
            ${pending && R.partial_ok && !f.source ? html`
              <input type="checkbox" checked=${S.sel[f.rel] !== false} disabled=${!!S.ui.reviewBusy || S.editing} title="include in Accept"
                     ref=${(el) => { if (el) { const hs = hselOf(f.rel); el.indeterminate = S.sel[f.rel] !== false && hs !== null && hs.length > 0; } }}
                     onclick=${(e) => e.stopPropagation()}
                     onchange=${(e) => toggleFileSel(f.rel, e.target.checked)} />` : null}
            <bdi dir="auto">${f.rel}</bdi>
            ${(f.clauses || []).map((c) => html`
              <span key=${c} class="clause" title=${(R.clause_texts || {})[c] || c}>${c}</span>`)}
            ${f.edited ? html`<span class="muted">(edited)</span>` : null}
            ${(() => {
              const hs = f.hunks || [];
              const sel = reviewSelection(R, f);
              if (sel === null) return html`<span class="a">+${f.added}</span><span class="r">\u2212${f.removed}</span>`;
              return html`<span class="muted small-text">(${pending ? 'selected' : 'accepted'} ${sel.length} of ${hs.length} hunks)</span>`;
            })()}
            ${pending && !f.source && R.partial_ok ? html`
              <button class="fedit" title="edit this file's proposed code" disabled=${!!S.ui.reviewBusy || !!S.ui.editSaving}
                      onClick=${(e) => {
                        e.stopPropagation();
                        switchDiffFile(f.rel, true);
                      }}>\u270E</button>` : null}
          </div>`)}
      </div>
      ${!D ? html`<div class="tip">${R.files.length ? 'Loading\u2026' : 'No files in this review.'}</div>` : (unified ? html`
        <div id="panes" class="unified">
          <div class="pane">
            <div class="pane-head">
              <bdi dir="auto">${S.diffRel}</bdi>
              <span class="row" style="gap:8px;align-items:center">
                <span>\u2212${preview.removed} / +${preview.added} lines</span>
                <button type="button" class="ghost small" id="copyTargetBtn"
                        title=${PDC.t('gui.diff.copy_target_title', null, PDC.lang === 'es' ? 'Copiar texto actualizado del archivo' : 'Copy updated file text')}
                        onClick=${copyTargetText}>${PDC.t('gui.msg.copy', null, 'Copy')}</button>
              </span>
            </div>
            <div class="code" hidden=${!!(pending && S.editing)}>${uniRows}</div>
            <textarea id="editBox" dir="auto" spellcheck="false" hidden=${!(pending && S.editing)} disabled=${!!S.ui.editSaving}
                      value=${activeDraft}
                      onInput=${(e) => {
                        const v = e.target.value;
                        setEditDraft(v);
                        if (R) {
                          const base = (S.ui.editDraft && S.ui.editDraft.rid === R.id && S.ui.editDraft.rel === S.diffRel)
                            ? S.ui.editDraft.baseAfter
                            : ((D && D.after) || '');
                          S.ui.editDraft = { rid: R.id, rel: S.diffRel, baseAfter: base, text: v };
                        }
                      }}
                      ref=${(el) => { editBox.current = el; if (el && S.editing && el.value !== activeDraft) el.value = activeDraft; }}></textarea>
          </div>
        </div>` : html`
        <div id="panes">
          <div class="pane">
            <div class="pane-head"><span>Old code</span><span>\u2212${preview.removed} lines</span></div>
            <div class="code" ref=${oldRef}>${oldRows}</div>
          </div>
          <div class="pane">
            <div class="pane-head">
              <span>Updated code</span>
              <span class="row" style="gap:8px;align-items:center">
                <span>+${preview.added} lines</span>
                <button type="button" class="ghost small" id="copyTargetBtn"
                        title=${PDC.t('gui.diff.copy_target_title', null, PDC.lang === 'es' ? 'Copiar texto actualizado del archivo' : 'Copy updated file text')}
                        onClick=${copyTargetText}>${PDC.t('gui.msg.copy', null, 'Copy')}</button>
              </span>
            </div>
            <div class="code" ref=${newRef} hidden=${!!(pending && S.editing)}>${newRows}</div>
            <textarea id="editBox" dir="auto" spellcheck="false" hidden=${!(pending && S.editing)} disabled=${!!S.ui.editSaving}
                      value=${activeDraft}
                      onInput=${(e) => {
                        const v = e.target.value;
                        setEditDraft(v);
                        if (R) {
                          const base = (S.ui.editDraft && S.ui.editDraft.rid === R.id && S.ui.editDraft.rel === S.diffRel)
                            ? S.ui.editDraft.baseAfter
                            : ((D && D.after) || '');
                          S.ui.editDraft = { rid: R.id, rel: S.diffRel, baseAfter: base, text: v };
                        }
                      }}
                      ref=${(el) => { editBox.current = el; if (el && S.editing && el.value !== activeDraft) el.value = activeDraft; }}></textarea>
          </div>
        </div>`)}
    </div>`;
}


export { hselOf, fileHunks, toggleHunk, toggleFileSel, buildHunkAnchor, computeRevisionToken, reanchorFileComments, listReviewComments, getStaleComments, requestRevision, isAlreadyResolvedResponse, hasUnsavedEditDraft, loadReview, loadDiffFile, reloadReview, decide, editBox, saveEdit, discardEdit, toggleEdit, cpTime, fetchCheckpoints, loadCheckpoints, restoreCheckpoint, branchFromCheckpoint, openGitDialog, openCheckpointsDialog, openArena, setDiffMode, markedCells, codeLine, uniLine, attemptComparePanel, DiffPane, ReviewPane };
