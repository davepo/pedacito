// pedacito gui view -- Live Campaign Cockpit (WP-8404). Plain DOM, no build,
// no framework and no network beyond the local /api/campaign/* routes. Colors
// come from the theme variables, so High-Contrast mode applies unchanged.
// Every server string reaches the page as a text node, never as HTML.
import { PDC, setPromptDraft, setView } from '../app.js';
import { knownCost, usageDom } from './usage.js';

const tt = (key, vars, fallback) => PDC.t('gui.campaign.' + key, vars || null, fallback);
const POLL_MS = 3000;
const TAKEOVER_KEY = 'pedacito_campaign_takeover';
const STATUS_TONE = {
  running: 'info', applied: 'success', completed: 'success', gated: 'warning',
  paused: 'warning', cooldown: 'warning', failed: 'error', blocked: 'error',
  pending: '',
};
const num = (v) => Number(v) || 0;
const pct = (v) => Math.max(0, Math.min(100, num(v)));
const money = (v) => '$' + num(v).toFixed(4);
const secs = (v) => num(v).toFixed(1) + 's';

function loadTakeover() {
  try { return JSON.parse(localStorage.getItem(TAKEOVER_KEY) || 'null'); } catch (e) { return null; }
}
function saveTakeover(v) {
  try {
    if (v) localStorage.setItem(TAKEOVER_KEY, JSON.stringify(v));
    else localStorage.removeItem(TAKEOVER_KEY);
  } catch (e) { /* storage may be unavailable; the banner then lasts this page only */ }
}

function statusBadge(status) {
  const tone = STATUS_TONE[status];
  return PDC.h('span', {
    class: 'tag campaign-badge' + (tone ? ' ' + tone : ''),
    'data-status': status || '',
    text: tt('st_' + status, null, status || '?'),
  });
}

function chip(text, cls) {
  return PDC.h('span', { class: 'tag campaign-chip' + (cls ? ' ' + cls : ''), text: text });
}

const VERDICT_STATES = {
  'Verified': { key: 'verified', exitCode: 0, tone: 'success' },
  'Partially verified': { key: 'partially_verified', exitCode: 2, tone: 'warning' },
  'Implemented': { key: 'implemented', exitCode: 3, tone: 'warning' },
  'Blocked': { key: 'blocked', exitCode: 4, tone: 'error' },
  'Budget exhausted': { key: 'budget_exhausted', exitCode: 5, tone: 'warning' },
  'Failed': { key: 'failed', exitCode: 1, tone: 'error' },
};

function verdictStateKey(value) {
  const state = value && typeof value === 'object' ? value.state : value;
  return Object.prototype.hasOwnProperty.call(VERDICT_STATES, state)
    ? VERDICT_STATES[state].key : '';
}

function verdictLabel(value) {
  const key = verdictStateKey(value);
  const fallback = value && typeof value === 'object' ? value.state : value;
  return key ? tt('verdict_state_' + key, null, fallback)
    : tt('verdict_unknown', null, 'Unknown verdict');
}

function isStoreErrorVerdict(value) {
  const v = value && typeof value === 'object' ? value : null;
  if (!v) return false;
  if (v.store_error) return true;
  const ownEvidence = String(v.evidence || v.source || '').toLowerCase();
  if (ownEvidence.includes('error') || ownEvidence.includes('corrupt')) return true;
  const rows = Array.isArray(v.work_packages) ? v.work_packages : null;
  return !!(rows && rows.some((row) => isStoreErrorVerdict(row)));
}

// Explicit backend provenance wins, but contradictory legacy or store-error
// rows always fail closed. Missing evidence is never promoted to authoritative.
function isLegacyVerdict(value) {
  const v = value && typeof value === 'object' ? value : null;
  if (!v || v.authoritative === false || v.legacy === true) return true;
  if (isStoreErrorVerdict(v)) return true;
  const ownEvidence = String(v.evidence || v.source || '').toLowerCase();
  if (ownEvidence.includes('legacy') || ownEvidence.includes('unverified')) return true;
  const rows = Array.isArray(v.work_packages) ? v.work_packages : null;
  if (rows && rows.some((row) => isLegacyVerdict(row))) return true;
  if (v.authoritative === true) return false;
  if (ownEvidence) return false;
  return !rows || !rows.length;
}

function verdictProvenance(value) {
  if (isStoreErrorVerdict(value)) return 'store-error';
  if (isLegacyVerdict(value)) return 'legacy';
  return 'authoritative';
}

function verdictProvenanceText(provenance) {
  if (provenance === 'store-error') {
    return tt('verdict_store_error', null, 'Verdict store error \u2014 unverified');
  }
  if (provenance === 'legacy') {
    return tt('verdict_legacy', null, 'Legacy / unverified \u2014 not proof of completion');
  }
  return tt('verdict_authoritative', null, 'Authoritative independent evidence');
}

function verdictTone(value) {
  const v = value && typeof value === 'object' ? value : {};
  const key = verdictStateKey(v);
  if (isStoreErrorVerdict(v)) return 'error';
  if (!key || isLegacyVerdict(v) || (key === 'verified' && v.verified !== true)) {
    return key === 'failed' || key === 'blocked' ? 'error' : 'warning';
  }
  return VERDICT_STATES[v.state].tone;
}

function verdictBadge(value) {
  const v = value && typeof value === 'object' ? value : {};
  const tone = verdictTone(v);
  const label = verdictLabel(v);
  const prov = verdictProvenance(v);
  const provenance = verdictProvenanceText(prov);
  return PDC.h('span', {
    class: 'tag campaign-badge ' + tone,
    'data-verdict-state': v.state || '',
    'data-verdict-provenance': prov,
    'aria-label': label + ' · ' + provenance,
    text: label,
  });
}

function pickerOptionLabel(c) {
  const verdict = c.verdict && typeof c.verdict === 'object'
    ? ' \u00B7 ' + verdictLabel(c.verdict) + (verdictProvenance(c.verdict) !== 'authoritative'
      ? ' (' + tt('verdict_legacy_short', null, 'unverified') + ')' : '') : '';
  return c.campaign_id + ' \u00B7 ' + (c.status ? tt('st_' + c.status, null, c.status) : '')
    + verdict + (c.goal ? ' \u00B7 ' + c.goal.slice(0, 48) : '');
}

function verdictText(value) {
  if (value == null) return '';
  if (typeof value !== 'object') return String(value);
  if (Array.isArray(value)) return value.map(verdictText).filter(Boolean).join(' · ');
  const parts = [];
  ['wp_id', 'task_id', 'code', 'reason', 'detail', 'message'].forEach((key) => {
    if (value[key] != null && typeof value[key] !== 'object') parts.push(String(value[key]));
  });
  if (parts.length) return parts.join(' · ');
  try { return JSON.stringify(value); } catch (e) { return String(value); }
}

function verdictList(titleKey, fallback, items) {
  if (!Array.isArray(items) || !items.length) return null;
  return PDC.h('div', { class: 'campaign-verdict-details' },
    PDC.h('strong', { class: 'small-text', text: tt(titleKey, null, fallback) }),
    PDC.h('ul', { class: 'campaign-verdict-list' },
      items.map((item) => PDC.h('li', { class: 'small-text', text: verdictText(item) }))));
}

function verdictChip(text, tone) {
  return chip(text, tone === 'error' ? 'error' : (tone === 'warning' ? 'warn' : 'info'));
}

function verdictPanel(value) {
  const title = tt('verdict_title', null, 'Completion verdict');
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return PDC.h('section', { class: 'campaign-panel campaign-verdict warning',
      'data-verdict-state': 'missing', role: 'status', 'aria-live': 'polite', 'aria-label': title },
    PDC.h('div', { class: 'campaign-verdict-head' },
      PDC.h('strong', { text: title }),
      PDC.h('span', { class: 'tag campaign-badge warning',
        text: tt('verdict_unknown', null, 'Unknown verdict') })),
    PDC.h('div', { class: 'note-box small-text',
      text: tt('verdict_missing', null, 'No completion verdict was supplied. Campaign status alone is not proof of completion.') }));
  }
  const v = value;
  const tone = verdictTone(v);
  const prov = verdictProvenance(v);
  const provTone = prov === 'store-error' ? 'error' : (prov === 'legacy' ? 'warning' : 'info');
  const key = verdictStateKey(v);
  const meta = key ? VERDICT_STATES[v.state] : null;
  const exitCode = v.exit_code != null ? v.exit_code : (meta ? meta.exitCode : '?');
  const rows = Array.isArray(v.work_packages) ? v.work_packages : [];
  const mainReason = v.reason ? verdictText(v.reason) : '';
  const extraReasons = Array.isArray(v.reasons)
    ? v.reasons.filter((item) => {
      const text = verdictText(item);
      return text && text !== mainReason;
    }) : [];
  return PDC.h('section', { class: 'campaign-panel campaign-verdict ' + tone,
    'data-verdict-state': v.state || 'unknown',
    'data-verdict-provenance': prov,
    role: 'status', 'aria-live': 'polite', 'aria-label': title },
  PDC.h('div', { class: 'campaign-verdict-head' },
    PDC.h('strong', { text: title }), verdictBadge(v)),
  PDC.h('div', { class: 'campaign-chips' },
    verdictChip(tt('verdict_exit_code', { code: exitCode }, 'Exit code: ' + exitCode), tone),
    verdictChip(verdictProvenanceText(prov), provTone)),
  mainReason ? PDC.h('div', { class: 'small-text',
    text: tt('verdict_reason', null, 'Reason') + ': ' + mainReason }) : null,
  verdictList('verdict_reasons', 'Reasons', extraReasons),
  verdictList('verdict_underlying_failures', 'Underlying failures', v.underlying_failures),
  verdictList('verdict_stop_reasons', 'Stop reasons', v.stop_reasons),
  rows.length ? PDC.h('div', { class: 'campaign-verdict-wps' },
    PDC.h('div', { class: 'campaign-section-title',
      text: tt('verdict_work_packages', null, 'Work package verdicts') }),
    PDC.h('ul', { class: 'campaign-verdict-list' }, rows.map((row) => {
      const rowTone = verdictTone(row);
      const rowExit = row.exit_code != null ? row.exit_code : '?';
      const reasons = Array.isArray(row.reasons) ? row.reasons : (row.reason ? [row.reason] : []);
      return PDC.h('li', { class: 'campaign-verdict-wp' },
        PDC.h('div', { class: 'campaign-verdict-head' },
          PDC.h('strong', { text: String(row.wp_id || '?') }), verdictBadge(row)),
        PDC.h('div', { class: 'campaign-chips' },
          verdictChip(tt('verdict_exit_code', { code: rowExit }, 'Exit code: ' + rowExit), rowTone),
          row.evidence ? verdictChip(tt('verdict_evidence', { evidence: verdictText(row.evidence) },
            'Evidence: ' + verdictText(row.evidence)), rowTone) : null,
          row.revision ? verdictChip(tt('verdict_revision', { revision: verdictText(row.revision) },
            'Revision: ' + verdictText(row.revision)), 'info') : null),
        verdictList('verdict_reasons', 'Reasons', reasons));
    }))) : null);
}

function meter(label, used, cap, usedText, capText) {
  const share = cap ? pct(used / cap * 100) : 0;
  return PDC.h('div', { class: 'campaign-meter' },
    PDC.h('div', { class: 'campaign-meter-head' },
      PDC.h('span', { text: label }),
      PDC.h('span', { class: 'muted small-text', text: usedText + ' / ' + capText })),
    PDC.h('div', { class: 'campaign-bar', role: 'progressbar', 'aria-valuemin': '0',
      'aria-valuemax': '100', 'aria-valuenow': String(Math.round(share)),
      'aria-label': label },
      PDC.h('span', { style: 'width:' + share + '%' })));
}

export function CampaignCockpit(container) {
  const st = {
    list: [], campaignId: '', detail: null, selected: '', error: '',
    takeover: loadTakeover(), loadedAt: 0, pending: false,
    showBlackboard: false, showSessions: false,
  };
  let timer = null;
  let stopped = false;
  let inFlight = false;
  let loadSeq = 0;
  let lastPickerSig = '';
  let lastRenderSig = '';

  const body = PDC.h('div', { class: 'campaign-body' });
  const planBox = PDC.h('div', { class: 'campaign-plan' });
  const picker = PDC.h('select', { class: 'grow', 'aria-label': tt('select', null, 'Campaign'),
    onchange: (e) => { st.campaignId = e.target.value; st.selected = ''; st.showBlackboard = false; st.showSessions = false; load(true); } });
  const root = PDC.h('div', { class: 'campaign-cockpit' },
    PDC.h('div', { class: 'ws-tools' },
      picker,
      PDC.h('button', { class: 'small', title: tt('refresh', null, 'Refresh'), text: '\u27F3',
        'aria-label': tt('refresh', null, 'Refresh'), onclick: () => load(true, true) })),
    body, planBox);
  container.appendChild(root);
  buildPlanForm();

  function call(path, payload, okText) {
    if (st.pending) return Promise.resolve(null);
    st.pending = true;
    return PDC.api(path, payload || {}).catch(() => ({ ok: false })).then((j) => {
      st.pending = false;
      if (j && j.ok) {
        if (okText) PDC.toast(okText);
      } else {
        PDC.toast((j && j.detail) || tt('error', null, 'Campaign action failed.'), true);
      }
      load(true);
      return j;
    });
  }

  function load(force, notify) {
    if (stopped) return;
    if (!root.isConnected) { stop(); return; }
    if (!force && (inFlight || (typeof document !== 'undefined' && document.hidden))) return;
    const seq = ++loadSeq;
    inFlight = true;
    PDC.api('/api/campaign/list').then((list) => {
      if (stopped || seq !== loadSeq) return null;
      if (!list || list._status === 400) {
        st.error = (list && list.detail) || '';
        st.list = []; st.detail = null; draw();
        return null;
      }
      st.error = '';
      st.list = list.campaigns || [];
      if (!st.campaignId || !st.list.some((c) => c.campaign_id === st.campaignId)) {
        st.campaignId = st.list.length ? st.list[0].campaign_id : '';
      }
      if (!st.campaignId) { st.detail = null; draw(); return null; }
      return PDC.api('/api/campaign/detail?id=' + encodeURIComponent(st.campaignId)).then((d) => {
        if (stopped || seq !== loadSeq) return;
        st.detail = d && d.ok ? d : null;
        if (!st.detail && d && d.detail) st.error = d.detail;
        st.loadedAt = Date.now();
        if (st.detail && st.takeover && st.takeover.campaign_id === st.campaignId
            && !st.detail.campaign.takeover_wp_id && st.detail.campaign.status !== 'paused') {
          st.takeover = null; saveTakeover(null);
        }
        draw();
      });
    }).catch(() => {
      if (stopped || seq !== loadSeq) return;
      st.error = tt('error', null, 'Campaign action failed.');
      draw();
    }).finally(() => {
      if (seq === loadSeq) inFlight = false;
    });
    if (force && notify) PDC.toast(tt('refreshed', null, 'Refreshed.'));
  }

  const onVisibility = () => {
    if (typeof document !== 'undefined' && !document.hidden && !stopped) load();
  };

  function start() {
    if (!timer) timer = setInterval(() => load(), POLL_MS);
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
  }
  function stop() {
    stopped = true;
    if (timer) clearInterval(timer);
    timer = null;
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
  }

  function buildPlanForm() {
    const goal = PDC.h('textarea', { rows: 2, class: 'grow', 'aria-label': tt('goal_label', null, 'Goal'),
      placeholder: tt('plan_placeholder', null, 'Describe the goal to plan\u2026') });
    const maxCost = PDC.h('input', { type: 'number', min: '0', step: '0.01', class: 'campaign-num',
      placeholder: tt('max_cost', null, 'max $') , 'aria-label': tt('max_cost', null, 'max $') });
    const maxMin = PDC.h('input', { type: 'number', min: '0', step: '1', class: 'campaign-num',
      placeholder: tt('max_minutes', null, 'max min'), 'aria-label': tt('max_minutes', null, 'max min') });
    planBox.append(
      PDC.h('div', { class: 'campaign-section-title', text: tt('plan_title', null, 'Plan a campaign') }),
      PDC.h('div', { class: 'muted small-text', text: tt('plan_hint', null, 'Plans are not run until you approve them. Each package gets its own checkpoint.') }),
      PDC.h('div', { class: 'ws-tools' }, goal),
      PDC.h('div', { class: 'ws-tools' }, maxCost, maxMin,
        PDC.h('button', { class: 'small primary', text: tt('plan_button', null, 'Plan Campaign'),
          onclick: () => {
            const text = goal.value.trim();
            if (!text) { PDC.toast(tt('plan_need_goal', null, 'Write a goal first.'), true); return; }
            const body = { goal: text };
            if (maxCost.value) body.max_cost = Number(maxCost.value);
            if (maxMin.value) body.max_minutes = Number(maxMin.value);
            PDC.api('/api/campaign/plan', body).then((j) => {
              if (j && j.ok) {
                goal.value = '';
                st.campaignId = j.campaign_id;
                PDC.toast(tt('plan_done', { id: j.campaign_id }, 'Plan saved as ' + j.campaign_id + '. Approve it before running.'));
                if (j.protected_branch && j.branch_warning) PDC.toast(j.branch_warning);
                load();
              } else PDC.toast((j && j.detail) || tt('error', null, 'Campaign action failed.'), true);
            });
          } })));
  }

  function captureScrollState() {
    const saved = [];
    let cur = body;
    while (cur && cur.nodeType === 1) {
      if (cur.scrollTop || cur.scrollLeft || cur.scrollHeight > cur.clientHeight) {
        saved.push([cur, cur.scrollTop, cur.scrollLeft]);
      }
      cur = cur.parentElement;
    }
    return saved;
  }

  function restoreScrollState(saved) {
    for (let i = 0; i < saved.length; i++) {
      const [el, top, left] = saved[i];
      if (el.scrollTop !== top) el.scrollTop = top;
      if (el.scrollLeft !== left) el.scrollLeft = left;
    }
  }

  function reconcileBody(nextNodes) {
    const existingByKey = new Map();
    Array.from(body.children).forEach((child) => {
      const k = child.dataset && child.dataset.key;
      if (k) existingByKey.set(k, child);
    });
    const desired = nextNodes.map((next) => {
      const k = next.dataset && next.dataset.key;
      const prev = k ? existingByKey.get(k) : null;
      if (prev && prev._renderSig === next._renderSig && prev.isEqualNode(next)) {
        return prev;
      }
      return next;
    });
    const keepSet = new Set(desired);
    Array.from(body.children).forEach((child) => {
      if (!keepSet.has(child)) child.remove();
    });
    for (let i = 0; i < desired.length; i++) {
      const target = desired[i];
      const cur = body.children[i] || null;
      if (cur !== target) {
        body.insertBefore(target, cur);
      }
    }
  }

  function tagNode(key, sig, node) {
    if (!node) return node;
    node.dataset.key = key;
    node._renderSig = sig;
    return node;
  }

  function draw() {
    const pickerSig = JSON.stringify(st.list.map((c) => [c.campaign_id, c.status, c.goal, c.verdict || null]));
    if (pickerSig !== lastPickerSig) {
      lastPickerSig = pickerSig;
      picker.textContent = '';
      st.list.forEach((c) => {
        picker.append(PDC.h('option', { value: c.campaign_id,
          selected: c.campaign_id === st.campaignId,
          text: pickerOptionLabel(c) }));
      });
    }
    if (st.campaignId && picker.value !== st.campaignId) picker.value = st.campaignId;
    picker.disabled = !st.list.length;
    const renderSig = JSON.stringify({
      id: st.campaignId,
      sel: st.selected,
      bb: st.showBlackboard,
      sess: st.showSessions,
      err: st.error,
      takeover: st.takeover,
      detail: st.detail,
    });
    if (renderSig === lastRenderSig) return;
    lastRenderSig = renderSig;
    const scrollSaved = captureScrollState();
    const nodes = [];
    if (st.error && !st.detail) {
      nodes.push(tagNode('err', st.error, PDC.h('div', { class: 'note-box err', text: st.error })));
    }
    if (!st.detail) {
      if (!st.error) nodes.push(tagNode('empty', 'none', PDC.h('div', { class: 'tip', text: tt('none', null, 'No campaigns in this project yet. Plan one below.') })));
    } else {
      nodes.push(...detailNodes(st.detail));
    }
    reconcileBody(nodes);
    restoreScrollState(scrollSaved);
  }

  function detailNodes(d) {
    const c = d.campaign;
    const b = d.budget;
    const usage = c.usage || b.usage || null;
    const campaignCost = usage && usage.money_evidence
      ? usage.money_evidence.known_cost : null;
    const wps = d.work_packages || [];
    if (st.takeover && st.takeover.campaign_id !== c.campaign_id) st.takeover = null;
    const out = [];
    out.push(tagNode('head', JSON.stringify([c.campaign_id, c.status, c.is_git, c.current_branch, c.use_worktrees, c.planner_profile, c.goal]),
      PDC.h('div', { class: 'campaign-head' },
        PDC.h('strong', { text: c.campaign_id }), ' ', statusBadge(c.status),
        PDC.h('span', { class: 'muted small-text', text: ' \u00B7 ' + (c.is_git ? tt('git', null, 'git') : tt('nogit', null, 'non-git'))
          + (c.is_git && c.current_branch ? ' (' + c.current_branch + ')' : '')
          + ' \u00B7 ' + (c.use_worktrees ? tt('worktrees', null, 'worktrees') : tt('overlay', null, 'serial overlay'))
          + (c.planner_profile ? ' \u00B7 ' + tt('planner', null, 'Planner') + ': ' + c.planner_profile : '') }),
        PDC.h('div', { class: 'muted small-text', text: c.goal || '' }),
        PDC.h('div', { class: 'muted small-text', text: tt('live', null, 'live \u00B7 refreshes every few seconds') }))));

    out.push(tagNode('verdict', JSON.stringify(d.verdict || null), verdictPanel(d.verdict)));

    const isProtectedBranch = !!(c.is_git && c.use_worktrees && (c.protected_branch || ['main', 'master'].includes(c.current_branch)));
    if (isProtectedBranch) {
      const targetBranch = c.suggested_branch || ('campaign/' + c.campaign_id);
      out.push(tagNode('branch', targetBranch + ':' + (c.current_branch || ''),
        PDC.h('div', { class: 'note-box campaign-branch-guide', role: 'status' },
          PDC.h('div', { text: tt('protected_branch_title', { branch: c.current_branch || 'main' },
            'Protected branch "' + (c.current_branch || 'main') + '" active') }),
          PDC.h('div', { class: 'small-text', text: tt('protected_branch_body', { branch: c.current_branch || 'main', target: targetBranch },
            'Worktree campaigns refuse to merge into protected branch "' + (c.current_branch || 'main') + '". Create and switch to "' + targetBranch + '" before running.') }),
          PDC.h('div', { class: 'ws-tools' },
            PDC.h('button', { class: 'small primary', text: tt('create_branch_btn', { branch: targetBranch }, 'Create & checkout ' + targetBranch),
              onclick: () => call('/api/git/branch', { name: targetBranch, checkout: true },
                tt('done_branch', { branch: targetBranch }, 'Switched to branch ' + targetBranch + '.')) })))));
    }

    if (st.takeover || c.takeover_wp_id) {
      const wp = st.takeover && st.takeover.wp_id ? st.takeover.wp_id : c.takeover_wp_id;
      out.push(tagNode('takeover', c.campaign_id + ':' + wp,
        PDC.h('div', { class: 'note-box campaign-banner', role: 'status' },
          PDC.h('div', { text: tt('banner_title', { wp: wp }, 'Manual takeover: ' + wp) }),
          PDC.h('div', { class: 'small-text', text: tt('banner_body', { wp: wp }, 'The campaign is paused while you work on ' + wp + '. When it is fixed, resume the campaign.') }),
          PDC.h('div', { class: 'ws-tools' },
            PDC.h('button', { class: 'small primary', text: tt('banner_resume', null, 'Resume Campaign'),
              onclick: () => call('/api/campaign/resume', { campaign_id: c.campaign_id }, tt('done_resume', null, 'Campaign resumed.')).then((j) => {
                if (j && j.ok) { st.takeover = null; saveTakeover(null); draw(); }
              }) })))));
    }

    const approveSem = tt('act_approve_plan', null, 'Approve Plan');
    const approveLabel = (PDC.personaLabel && PDC.personaLabel('approve_plan', '')) || approveSem;
    const approveTitle = (PDC.picardTitle && PDC.picardTitle(approveSem)) || null;
    out.push(tagNode('actions', JSON.stringify([c.campaign_id, c.approved, c.status, !!(st.takeover || c.takeover_wp_id), approveLabel]),
      PDC.h('div', { class: 'campaign-actions ws-tools' },
        c.approved ? null : PDC.h('button', { class: 'small primary', text: approveLabel, title: approveTitle,
          onclick: () => call('/api/campaign/approve', { campaign_id: c.campaign_id }, tt('done_approve', null, 'Plan approved.')) }),
        c.approved && !st.takeover && !c.takeover_wp_id && !['running', 'paused', 'completed'].includes(c.status)
          ? PDC.h('button', { class: 'small primary', text: tt('act_run', null, 'Run'),
            onclick: () => call('/api/campaign/run', { id: c.campaign_id }, tt('done_run', null, 'Campaign run started. Follow the work packages below.')) })
          : null,
        c.status === 'paused'
          ? PDC.h('button', { class: 'small', text: tt('act_resume', null, 'Resume'),
            onclick: () => call('/api/campaign/resume', { campaign_id: c.campaign_id }, tt('done_resume', null, 'Campaign resumed.')) })
          : (c.status === 'completed' ? null : PDC.h('button', { class: 'small', text: tt('act_pause', null, 'Pause'),
            onclick: () => call('/api/campaign/pause', { campaign_id: c.campaign_id }, tt('done_pause', null, 'Campaign paused.')) })))));

    out.push(tagNode('burn', JSON.stringify(b),
      PDC.h('div', { class: 'campaign-burn' },
        meter(tt('elapsed', null, 'Elapsed'), b.elapsed_seconds, (b.max_minutes || 0) * 60,
          secs(b.elapsed_seconds), b.max_minutes ? (num(b.max_minutes).toFixed(1) + 'm') : tt('unbounded', null, 'unbounded')),
        (campaignCost && campaignCost.amount_micro_usd == null)
          || (!usage && b.cost_usd == null)
          ? PDC.h('div', { class: 'muted small-text', text: tt('cost', null, 'Cost') + ': unknown' })
          : meter(tt('cost', null, 'Cost'),
            campaignCost ? Number(campaignCost.amount_micro_usd) / 1000000 : b.cost_usd,
            b.max_cost || 0,
            usage ? knownCost(usage) : money(b.cost_usd) + ' [provisional]',
            b.max_cost != null ? money(b.max_cost) : tt('unbounded', null, 'unbounded')),
        PDC.h('div', { class: 'muted small-text', text: tt('tokens', null, 'Tokens in / out') + ': ' +
          PDC.fmtInt(b.tokens_in) + ' / ' + PDC.fmtInt(b.tokens_out) + (b.cached_tokens ? ' \u00B7 ' + tt('cached', null, 'cached') + ' ' + PDC.fmtInt(b.cached_tokens) : '') }),
        b.exceeded ? PDC.h('div', { class: 'note-box err', text: tt('over_budget', null, 'Budget reached: the campaign pauses at the cap.') }) : null)));

    out.push(tagNode('usage', JSON.stringify(usage), usage
      ? usageDom(usage, { compact: true })
      : PDC.h('div', { class: 'usage-evidence compact', role: 'status',
        text: tt('usage_empty', null, 'No usage evidence yet') })));

    out.push(tagNode('wp-title', '1', PDC.h('div', { class: 'campaign-section-title', text: tt('wp_title', null, 'Work packages') })));
    if (!wps.length) out.push(tagNode('no-wp', '1', PDC.h('div', { class: 'tip', text: tt('no_wp', null, 'This campaign has no work packages.') })));
    wps.forEach((wp) => out.push(tagNode('wp:' + wp.wp_id, JSON.stringify([wp, wp.wp_id === st.selected]), wpCard(c, wp))));

    const sel = wps.find((w) => w.wp_id === st.selected);
    if (sel) out.push(tagNode('selected:' + sel.wp_id, JSON.stringify([sel, st.showBlackboard, st.showSessions, d.panels]), selectedPanel(c, sel, d)));

    out.push(tagNode('leases-title', '1', PDC.h('div', { class: 'campaign-section-title', text: tt('leases_title', null, 'Model leases') })));
    const active = (d.leases && d.leases.active) || [];
    const waiters = (d.leases && d.leases.waiters) || [];
    if (!active.length && !waiters.length) out.push(tagNode('no-lease', '1', PDC.h('div', { class: 'muted small-text', text: tt('no_lease', null, 'no lease') })));
    active.forEach((l, i) => out.push(tagNode('lease:' + i, JSON.stringify(l), PDC.h('div', { class: 'small-text' },
      chip(l.model_id || '?', 'info'), ' ', PDC.h('span', { class: 'muted', text: (l.hosted ? tt('hosted', null, 'hosted API') : tt('local', null, 'local')) + ' \u00B7 ' + (l.server_url || '') + ' \u00B7 ' + (l.session_id || '') })))));
    waiters.forEach((w, i) => out.push(tagNode('waiter:' + i, JSON.stringify(w), PDC.h('div', { class: 'small-text muted', text: (w.model_id || '?') + ' \u00B7 ' + tt('waiting', null, 'waiting') + ' #' + (w.queue_position || '') }))));
    return out;
  }

  function wpCard(c, wp) {
    const deps = wp.dependencies || [];
    const locks = wp.mutex_groups || [];
    const leases = wp.leases || [];
    const workerProfile = wp.assigned_profile || wp.worker_profile || wp.profile || wp.profile_tier || '-';
    return PDC.h('div', { class: 'campaign-wp' + (wp.wp_id === st.selected ? ' on' : ''), 'data-wp': wp.wp_id },
      PDC.h('button', { class: 'campaign-wp-head ghost', 'aria-pressed': wp.wp_id === st.selected ? 'true' : 'false',
        onclick: () => { st.selected = wp.wp_id === st.selected ? '' : wp.wp_id; draw(); } },
        PDC.h('strong', { text: wp.wp_id }), ' ', statusBadge(wp.status),
        wp.title ? PDC.h('span', { class: 'muted small-text', text: ' ' + wp.title }) : null),
      PDC.h('div', { class: 'campaign-chips' },
        chip(tt('profile', null, 'Profile') + ': ' + workerProfile),
        deps.length ? chip(tt('deps', null, 'Depends on') + ': ' + deps.join(', ')) : null,
        locks.map((g) => chip('\u26BF ' + g, 'warn')),
        leases.length ? leases.map((l) => chip(tt('lease', null, 'Lease') + ': ' + (l.model_id || '?'), 'info')) : chip(tt('no_lease', null, 'no lease'), 'muted'),
        wp.repair_attempts ? chip('repairs ' + wp.repair_attempts) : null,
        wp.escalated ? chip(tt('escalated', null, 'escalated'), 'error') : null),
      wp.error ? PDC.h('div', { class: 'small-text muted', text: wp.error }) : null,
      wp.steer_note ? PDC.h('div', { class: 'small-text', text: tt('steer_note', null, 'Steering') + ': ' + wp.steer_note }) : null);
  }

  function selectedPanel(c, wp, d) {
    const cid = c.campaign_id;
    const wid = wp.wp_id;
    const links = wp.links || {};
    const actions = [
      PDC.h('button', { class: 'small', text: tt('act_steer', null, 'Steer'), onclick: () => {
        PDC.prompt(tt('steer_prompt', { wp: wid }, 'Steering note for ' + wid), wp.steer_note || '').then((note) => {
          if (note && note.trim()) call('/api/campaign/steer', { campaign_id: cid, wp_id: wid, note: note.trim() }, tt('done_steer', null, 'Steering note saved.'));
        });
      } }),
      PDC.h('button', { class: 'small', text: tt('act_reassign', null, 'Reassign Profile'), onclick: () => {
        PDC.prompt(tt('reassign_prompt', { wp: wid }, 'Worker profile for ' + wid), wp.profile_tier || '').then((profile) => {
          if (profile && profile.trim()) call('/api/campaign/reassign', { campaign_id: cid, wp_id: wid, profile: profile.trim() }, tt('done_reassign', null, 'Profile reassigned.'));
        });
      } }),
      wp.status === 'gated' ? PDC.h('button', { class: 'small primary', text: tt('act_gate_approve', null, 'Approve Gate'),
        onclick: () => call('/api/campaign/gate', { campaign_id: cid, wp_id: wid, decision: 'approve' }, tt('done_gate', null, 'Gate approved.')) }) : null,
      wp.status === 'gated' ? PDC.h('button', { class: 'small danger', text: tt('act_gate_reject', null, 'Reject Gate'),
        onclick: () => {
          PDC.prompt(tt('reject_prompt', { wp: wid }, 'Why reject the gate on ' + wid + '? (optional)'), '').then((reason) => {
            if (reason === null) return;
            call('/api/campaign/gate', { campaign_id: cid, wp_id: wid, decision: 'reject', reason: reason }, tt('done_gate_reject', null, 'Gate rejected.'));
          });
        } }) : null,
      wp.checkpoint_id ? PDC.h('button', { class: 'small danger', text: tt('act_restore', null, 'Restore Checkpoint'),
        onclick: () => {
          PDC.confirm(tt('restore_confirm', { wp: wid }, 'Restore the workspace to the checkpoint taken before ' + wid + ' ran? Files changed since then are overwritten.'), tt('act_restore', null, 'Restore Checkpoint'), true).then((ok) => {
            if (ok) call('/api/campaign/restore', { campaign_id: cid, wp_id: wid }, tt('done_restore', null, 'Workspace restored.'));
          });
        } }) : null,
      PDC.h('button', { class: 'small primary', text: tt('act_takeover', null, 'Take Over Manually'),
        onclick: () => takeover(cid, wid) }),
    ];
    const panels = [
      links.checkpoint_id ? PDC.h('button', { class: 'small ghost', text: tt('open_checkpoints', null, 'Checkpoints / Undo'),
        onclick: () => import('./review.js').then((m) => m.openCheckpointsDialog()) }) : null,
      PDC.h('button', { class: 'small ghost', text: tt('open_trace', null, 'Execution Trace'),
        onclick: () => { if (PDC.openWsTab) PDC.openWsTab('trace'); } }),
      PDC.h('button', { class: 'small ghost', text: tt('open_review', null, 'Diff / Review'),
        onclick: () => { const el = document.getElementById('diffPanel'); if (el) el.scrollIntoView({ block: 'nearest' }); } }),
      PDC.h('button', { class: 'small ghost', text: tt('open_blackboard', null, 'Blackboard'),
        onclick: () => { st.showBlackboard = !st.showBlackboard; draw(); } }),
      PDC.h('button', { class: 'small ghost', text: tt('open_sessions', null, 'Session Tree'),
        onclick: () => { st.showSessions = !st.showSessions; draw(); } }),
    ];
    const notes = [];
    if (st.showBlackboard) {
      const bb = (d.panels && d.panels.blackboard) || {};
      const locks = bb.mutex_locks || {};
      notes.push(PDC.h('div', { class: 'campaign-panel' },
        PDC.h('div', { class: 'campaign-section-title', text: tt('open_blackboard', null, 'Blackboard') }),
        PDC.h('div', { class: 'small-text', text: tt('blackboard_scope', null, 'Scope') + ': ' + (bb.scope || '') }),
        PDC.h('div', { class: 'small-text', text: tt('mutex_title', null, 'Mutex locks') + ': ' + (Object.keys(locks).length ? Object.keys(locks).map((k) => k + ' (' + locks[k].join(', ') + ')').join('; ') : '-') })));
    }
    if (st.showSessions) {
      notes.push(PDC.h('div', { class: 'campaign-panel' },
        PDC.h('div', { class: 'campaign-section-title', text: tt('open_sessions', null, 'Session Tree') }),
        PDC.h('div', { class: 'small-text', text: tt('session_branch', null, 'Session branch') + ': ' + (wp.session_branch_id || '-') }),
        PDC.h('div', { class: 'small-text', text: tt('worktree', null, 'Worktree') + ': ' + (wp.worktree_path || '-') })));
    }
    return PDC.h('div', { class: 'campaign-panel selected' },
      PDC.h('div', { class: 'campaign-section-title', text: wid + ' \u00B7 ' + tt('actions', null, 'Actions') }),
      PDC.h('div', { class: 'ws-tools campaign-actions' }, actions),
      PDC.h('div', { class: 'campaign-section-title', text: tt('links_title', null, 'Native panels') }),
      PDC.h('div', { class: 'ws-tools campaign-actions' }, panels),
      notes);
  }

  function takeover(cid, wid) {
    if (st.pending) return;
    st.pending = true;
    PDC.api('/api/campaign/takeover', { campaign_id: cid, wp_id: wid }).then((j) => {
      st.pending = false;
      if (!j || !j.ok) { PDC.toast((j && j.detail) || tt('error', null, 'Campaign action failed.'), true); return; }
      st.takeover = { campaign_id: cid, wp_id: wid, worktree_path: j.worktree_path || '', session_branch_id: j.session_branch_id || '' };
      saveTakeover(st.takeover);
      const row = j.work_package || {};
      const known = (st.detail && st.detail.work_packages || []).find((w) => w.wp_id === wid) || {};
      const files = (row.target_files || known.target_files || []).join(', ') || '-';
      setPromptDraft(tt('takeover_prompt', {
        wp: wid, id: cid, files: files, worktree: j.worktree_path || '-', checkpoint: j.checkpoint_id || '-',
      }, 'Manual takeover of ' + wid + ' (campaign ' + cid + '). The campaign stays paused until you resume it from the Campaign cockpit.\nTarget files: ' + files + '\nWorktree: ' + (j.worktree_path || '-') + '\nCheckpoint: ' + (j.checkpoint_id || '-')), 'task');
      setView('chat');
      if (PDC.openWsTab) PDC.openWsTab('campaign');
      PDC.toast(tt('done_takeover', { wp: wid }, 'Manual takeover of ' + wid + ': the campaign is paused. Fix it in Task/Diff mode.'));
      load();
    }).catch(() => { st.pending = false; PDC.toast(tt('error', null, 'Campaign action failed.'), true); });
  }

  load();
  start();
  return { destroy: stop, reload: load };
}

PDC.CampaignCockpit = CampaignCockpit;
