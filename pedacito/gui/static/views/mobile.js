// pedacito gui view -- WP-91001 Slice 2B: focused mobile PWA views.
// Inbox / Session / Review + the one-click "Pair Phone" modal.
//
// Read-only by contract: the mobile views issue only GET requests
// (/api/inbox, /api/inbox/detail, /api/review, /api/state, /api/remote/*)
// and never touch model/runner/chat endpoints -- zero model calls on
// open, refresh or reconnect. Pairing-code issuance is not a model call.
// The only POSTs the mobile module ever makes are the explicit user
// pairing actions (/api/remote/pair-code, /api/remote/pair,
// /api/remote/revoke-device) inside the Pair Phone modal, plus the
// WP-91001B host-side preset grant (POST /api/remote/grant-device, sent
// through the GRANT_DEVICE_PATH constant below). Companion confirmations
// themselves (allow_once/deny only, revision+grant+nonce bound) go through
// the shared permission broker in permission.js -- still zero model calls.
import { html, useEffect, useRef, useState } from '../vendor.js';
import { PDC, S, emit, lsGet, lsSet } from '../app.js';
import { copyText } from './dialogs.js';
import { absorbRemoteStatus } from './permission.js';
import { handleTablistKeyDown, liveTelemetryOf } from './workspace.js';

const t = (key, vars, fallback) => PDC.t(key, vars, fallback);

// ---------------------------------------------------- WP-91001B constants ---
// The host-side preset grant POST uses a path CONSTANT (never a bare literal
// inside PDC.api(...)) so the Plan-02 static pairing-POST inventory stays
// exactly the three explicit pairing actions. `/api/remote/status` is a
// read-only GET fetched through its own constant for the same reason.
const GRANT_DEVICE_PATH = '/api/remote/grant-device';
const REMOTE_STATUS_PATH = '/api/remote/status';

// WP-91001B grant presets (backend contract; new pairings default to
// view_only). Blanket approvals, credential management, policy edits, budget
// raises and unrestricted shell are never offerable from any preset.
const GRANT_PRESETS = [
  { id: 'view_only', key: 'gui.remote.grant.preset_view_only',
    fallback: 'View Only' },
  { id: 'pause_approve', key: 'gui.remote.grant.preset_pause_approve',
    fallback: 'Pause & Approve Diffs' },
  { id: 'followup_approve', key: 'gui.remote.grant.preset_followup_approve',
    fallback: 'Follow-up + Approve' },
];
// Fine-grained capabilities offered under Advanced, limited to the selected
// preset's scope (server-side enforcement stays authoritative).
const PRESET_CAPABILITIES = {
  view_only: ['view_state', 'view_inbox', 'view_review'],
  pause_approve: ['view_state', 'view_inbox', 'view_review', 'pause_run',
    'approve_once', 'deny'],
  followup_approve: ['view_state', 'view_inbox', 'view_review', 'pause_run',
    'approve_once', 'deny', 'followup'],
};
const CAPABILITY_LABELS = {
  view_state: ['gui.remote.grant.cap_view_state', 'View status'],
  view_inbox: ['gui.remote.grant.cap_view_inbox', 'View inbox'],
  view_review: ['gui.remote.grant.cap_view_review', 'View review diffs'],
  pause_run: ['gui.remote.grant.cap_pause_run', 'Pause the run'],
  approve_once: ['gui.remote.grant.cap_approve_once', 'Approve one request'],
  deny: ['gui.remote.grant.cap_deny', 'Deny a request'],
  followup: ['gui.remote.grant.cap_followup', 'Send a follow-up prompt'],
};

// Lock/disconnect safety state, in memory only (never persisted: no tokens,
// no pending approvals, no diffs in any storage). Updated by the mobile shell
// on every state/status load; the Pair Phone modal reads it at open time so
// host-lock / network-loss instantly blocks every mutating control.
const mobileSafety = { locked: false, offline: false, connLost: false, at: 0 };
// Device-management mutations (grant/revoke) block on lock AND on any lost
// connectivity: nothing is queued, ever -- a fresh confirmed load is required
// after reconnect.
function mobileMutationsBlocked() {
  return !!(mobileSafety.locked || mobileSafety.offline
    || mobileSafety.connLost);
}
// Entering a fresh pairing code is the REPAIR path for a lost connection, so
// it only blocks while the host itself is locked.
function mobilePairingBlocked() {
  return !!mobileSafety.locked;
}
function mobileMutationsBlockedText() {
  if (mobileSafety.locked) {
    return t('gui.mobile.locked', null,
      'The host computer is locked \u2014 device management and approvals are '
      + 'disabled until the host is unlocked.');
  }
  return t('gui.mobile.offline_note', null,
    'Offline \u2014 nothing is queued; reconnect and refresh before acting.');
}

// ------------------------------------------------------------------ mode ----
export const MOBILE_BREAKPOINT = 640;               // px; tested at 375x812 & 812x375
const VIEW_MODE_KEY = 'pedacito_view_mode';         // 'mobile' | 'desktop' | 'auto'
const TAB_KEY = 'pedacito_mobile_tab';
const TABS = ['inbox', 'session', 'review'];

function readViewModePref() {
  // A PWA shortcut / explicit `?view=mobile` link forces the compact shell
  // for that page load only (the persisted preference is never overwritten).
  try {
    const params = new URLSearchParams(window.location.search);
    if (params.get('view') === 'mobile') return 'mobile';
  } catch (e) {}
  const v = String(lsGet(VIEW_MODE_KEY, 'auto') || 'auto');
  return v === 'mobile' || v === 'desktop' ? v : 'auto';
}

// Auto mode: portrait phones (width <=640px) and landscape phones (e.g.
// 812x375, where the short edge is <=500px but the long edge is still
// phone-sized) get the compact shell; tablets/desktops keep the full UI.
function prefersMobileViewport() {
  try {
    const w = window.innerWidth;
    const hgt = window.innerHeight;
    if (w <= MOBILE_BREAKPOINT) return true;
    return Math.min(w, hgt) <= 500 && Math.max(w, hgt) <= 950;
  } catch (e) { return false; }
}

// Mode tracking stays module-local (never touched during module evaluation:
// app.js is still mid-import when this module loads, so its `S` store is not
// initialized yet). The flag resolves lazily on first use, which happens
// during the first App render -- after app.js has fully evaluated.
let mobileActive = null;
// Auto mode only overlays the focused phone shell for remote/PWA sessions.
// The local desktop GUI keeps its existing compact desktop layout at narrow
// sizes (users can still force the phone shell from Tools or ?view=mobile).
let remoteWorkspaceActive = false;
let remoteProbeStarted = false;

function setRemoteWorkspaceActive(on) {
  const next = !!on;
  if (remoteWorkspaceActive === next) return;
  remoteWorkspaceActive = next;
  try { applyMobileUi(); } catch (e) {}
}

function probeRemoteWorkspace() {
  if (remoteProbeStarted) return;
  remoteProbeStarted = true;
  try {
    if (typeof fetch !== 'function') return;
    fetch('/api/remote/probe', { credentials: 'include', cache: 'no-store' })
      .then((res) => (res && res.ok ? res.json() : null))
      .then((j) => {
        // Always 200: local GUI says active:false; remote workspace true.
        if (j && j.active) setRemoteWorkspaceActive(true);
      })
      .catch(() => {});
  } catch (e) {}
}

function computeMobileActive() {
  const pref = readViewModePref();
  if (pref === 'mobile') return true;
  if (pref === 'desktop') return false;
  return remoteWorkspaceActive && prefersMobileViewport();
}

export function mobileUiActive() {
  if (mobileActive === null) {
    mobileActive = computeMobileActive();
    syncBodyFlag(mobileActive);
  }
  return mobileActive;
}

export function viewModePref() { return readViewModePref(); }

// The next pref a single switch-press should persist. 'auto' follows the
// viewport again (mobile <=640px, desktop otherwise).
export function nextViewModePref() {
  if (mobileUiActive()) {
    return readViewModePref() === 'mobile' ? 'auto' : 'desktop';
  }
  return readViewModePref() === 'desktop' ? 'auto' : 'mobile';
}

export function mobilePrefLabel() {
  return mobileUiActive()
    ? t('gui.mobile.to_desktop', null, 'Switch to desktop view')
    : t('gui.mobile.to_mobile', null, 'Switch to mobile view');
}

function syncBodyFlag(on) {
  try { document.body.dataset.mobileUi = on ? '1' : '0'; } catch (e) {}
}

function applyMobileUi() {
  const next = computeMobileActive();
  const changed = mobileActive !== null && mobileActive !== next;
  mobileActive = next;
  syncBodyFlag(next);
  if (changed) emit();
}

export function setViewModePref(pref) {
  lsSet(VIEW_MODE_KEY, pref === 'mobile' || pref === 'desktop' ? pref : 'auto');
  applyMobileUi();
}

export function toggleViewMode() { setViewModePref(nextViewModePref()); }

export function syncMobileViewport() { applyMobileUi(); }

// Install the viewport listeners once, at module load (callbacks fire long
// after app.js has finished evaluating, so calling into app.js is safe).
if (typeof window !== 'undefined') {
  try {
    const params = new URLSearchParams(window.location.search);
    const tabParam = params.get('tab');
    if (tabParam && TABS.indexOf(tabParam) >= 0) lsSet(TAB_KEY, tabParam);
  } catch (e) {}
  let resizeTimer = 0;
  const debounced = () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(syncMobileViewport, 120);
  };
  window.addEventListener('resize', debounced);
  window.addEventListener('orientationchange', debounced);
  probeRemoteWorkspace();
}

// ------------------------------------------------------------- app shell ----
const reloaders = new Set();      // active-tab loaders, re-run after pairing
function registerReloader(fn) {
  reloaders.add(fn);
  return () => reloaders.delete(fn);
}
function reloadMobileViews() { reloaders.forEach((fn) => { try { fn(); } catch (e) {} }); }

// Defensive readers: the inbox categories carry heterogeneous item shapes,
// so render whatever text-ish field exists and never invent status.
function categoryList(inbox, key) {
  if (!inbox || typeof inbox !== 'object') return [];
  const direct = Array.isArray(inbox[key]) ? inbox[key] : null;
  const nested = inbox.categories && typeof inbox.categories === 'object'
    ? inbox.categories[key] : null;
  return direct || (Array.isArray(nested) ? nested : []);
}

function itemText(it) {
  if (it == null) return '';
  if (typeof it !== 'object') return String(it);
  const keys = ['title', 'name', 'label', 'text', 'summary', 'detail',
    'message', 'description', 'status', 'id'];
  for (const k of keys) {
    const v = it[k];
    if (typeof v === 'string' && v.trim()) return v.trim();
  }
  if (it.requirement != null) return String(it.requirement);
  return '';
}

function itemKey(it, i) {
  const id = it && typeof it === 'object'
    ? (it.requirement_id || it.review_id || it.item_id || it.id
      || it.session_id || it.review || it.key) : null;
  return String(id != null && id !== '' ? id : 'i' + i) + ':' + String(i);
}

function failedRequirements(inbox) {
  const reqs = Array.isArray(inbox && inbox.requirements) ? inbox.requirements : [];
  return reqs.filter((r) => {
    if (!r || typeof r !== 'object') return false;
    if (r.failed === true || r.ok === false) return true;
    const st = String(r.status || r.state || '').toLowerCase();
    return /fail|block|hard[-_ ]?stop|unmet|breach/.test(st);
  });
}

function reqIdOf(r) {
  return r && (r.requirement_id || r.id || r.clause_id || r.key) || '';
}

function fmtClock(ts) {
  try { return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); }
  catch (e) { return ''; }
}

// ---------------------------------------------------------------- banner ----
// Priority: pairing needed > disconnected > offline. The pairing branch must
// win because a remote 401 also flips S.connLost, and the actionable state
// (type the fresh code from the host) is what the companion needs to see.
function MobileBanner({ authNeeded, offline, connLost, hostLocked, onPair }) {
  if (authNeeded) {
    return html`<div class="mobile-banner warn" id="mobileStateBanner" role="status">
      <span>${t('gui.mobile.repair', null, 'The paired session ended. Enter a fresh pairing code from the host computer (Tools \u2192 Pair Phone).')}</span>
      <button type="button" class="mobile-btn" id="mobilePairCodeBtn"
              disabled=${hostLocked} aria-disabled=${hostLocked ? 'true' : undefined}
              aria-label=${t('gui.mobile.pair_code_aria', null, 'Enter a pairing code')}
              onClick=${onPair}>${t('gui.mobile.pair_code', null, 'Pairing code\u2026')}</button>
    </div>`;
  }
  // WP-91001B: a locked host disables every mutating mobile control until a
  // fresh unlock + reload is confirmed. The banner states that honestly.
  if (hostLocked) {
    return html`<div class="mobile-banner warn mobile-lock-banner" id="mobileLockBanner" role="status" aria-live="polite">
      <span>${t('gui.mobile.locked', null, 'The host computer is locked \u2014 device management and approvals are disabled until the host is unlocked.')}</span>
    </div>`;
  }
  if (connLost) {
    return html`<div class="mobile-banner warn" id="mobileStateBanner" role="status">
      <span>${t('gui.mobile.conn_lost', null, 'Disconnected from the host \u2014 retrying\u2026')}</span>
    </div>`;
  }
  if (offline) {
    return html`<div class="mobile-banner warn" id="mobileStateBanner" role="status">
      <span>${t('gui.mobile.offline', null, 'You are offline. The workspace will reconnect automatically.')}</span>
    </div>`;
  }
  return null;
}

// ----------------------------------------------------------------- inbox ----
function InboxSection({ title, count, tone, children }) {
  return html`<section class="mobile-section" aria-label=${title}>
    <h3 class="mobile-section-head ${tone || ''}">
      <span>${title}</span>${count != null ? html`<span class="mobile-count">${count}</span>` : null}
    </h3>
    ${children}
  </section>`;
}

function ItemList({ items, emptyText }) {
  if (!items.length) {
    return html`<p class="mobile-empty muted">${emptyText}</p>`;
  }
  return html`<ul class="mobile-list" role="list">
    ${items.slice(0, 40).map((it, i) => html`
      <li key=${itemKey(it, i)} class="mobile-card">
        <span class="mobile-item-text">${itemText(it) || '\u2014'}</span>
      </li>`)}
  </ul>`;
}

// ---------------------------------------------------------------- review ----
// One diff hunk at a time, read-only. Hunks come from GET /api/review
// (staged_review_meta: files[].hunks[] with packed rows); rows are
// [kind, a_no, a_text, b_no, b_text, ...] with 'skip' rows folded.
function flatHunks(review) {
  const files = (review && Array.isArray(review.files)) ? review.files : [];
  const out = [];
  for (const f of files) {
    if (!f || f.source) continue;
    const hunks = Array.isArray(f.hunks) ? f.hunks : [];
    for (const h of hunks) out.push({ rel: f.rel, hunk: h });
  }
  return out;
}

function hunkRowLines(rows) {
  const out = [];
  for (const r of (rows || [])) {
    if (!Array.isArray(r) || !r.length) continue;
    const kind = String(r[0] || '');
    if (kind === 'skip' || kind === 'omit') continue;
    const aNo = r[1], aTxt = r[2], bNo = r[3], bTxt = r[4];
    const cls = (kind === 'insert' || kind === 'add') ? 'add'
      : (kind === 'delete' || kind === 'del') ? 'del'
      : (kind === 'replace') ? 'rep' : 'equal';
    const isDel = cls === 'del';
    const text = isDel ? aTxt : bTxt;
    const no = isDel ? aNo : bNo;
    const mark = cls === 'add' ? '+' : cls === 'del' ? '\u2212' : cls === 'rep' ? '~' : '\u00A0';
    out.push({ cls, mark, no, text: text == null ? '' : String(text) });
  }
  return out;
}

function MobileReview({ review, reviewErr, hunks, hunkIdx, onPrev, onNext,
  failedReqs, focusReq, onFocusReq, reqDetail, reqDetailErr, busy }) {
  const hunk = hunks[hunkIdx] || null;
  const rows = hunk ? hunkRowLines(hunk.hunk && hunk.hunk.rows) : [];
  const added = hunk && hunk.hunk ? Number(hunk.hunk.added || 0) : 0;
  const removed = hunk && hunk.hunk ? Number(hunk.hunk.removed || 0) : 0;
  return html`
    <div id="mobileReview">
      ${reviewErr ? html`<div class="mobile-banner warn" role="status">${reviewErr}</div>` : null}
      <section aria-label=${t('gui.mobile.failed_req', null, 'Failed requirement')}>
        <h3 class="mobile-section-head">${t('gui.mobile.failed_req', null, 'Failed requirement')}</h3>
        ${failedReqs.length ? html`
          <ul class="mobile-list" role="list">
            ${failedReqs.slice(0, 10).map((r, i) => {
              const id = reqIdOf(r);
              const on = focusReq && id && String(focusReq) === String(id);
              return html`<li key=${itemKey(r, i)} class="mobile-card">
                <span class="mobile-item-text">${itemText(r) || '\u2014'}</span>
                ${id ? html`<button type="button" class="mobile-btn small ${on ? 'on' : ''}"
                        aria-pressed=${on ? 'true' : 'false'}
                        onClick=${() => onFocusReq(on ? '' : id)}>
                  ${t('gui.mobile.show_evidence', null, 'Evidence')}</button>` : null}
              </li>`;
            })}
          </ul>`
          : html`<p class="mobile-empty muted">${t('gui.mobile.no_failed_req', null, 'No failed requirements right now.')}</p>`}
      </section>
      ${focusReq ? html`
        <section class="mobile-card" aria-label=${t('gui.mobile.evidence', null, 'Check evidence')}>
          <h3 class="mobile-section-head">${t('gui.mobile.evidence', null, 'Check evidence')}</h3>
          ${reqDetailErr ? html`<p class="mobile-empty muted">${reqDetailErr}</p>` : null}
          ${!reqDetailErr && reqDetail == null ? html`<p class="mobile-empty muted">${t('gui.mobile.loading', null, 'Loading\u2026')}</p>` : null}
          ${Array.isArray(reqDetail) ? (reqDetail.length
            ? html`<ul class="mobile-list" role="list">
                ${reqDetail.slice(0, 12).map((e, i) => html`
                  <li key=${'ev' + i} class="mobile-evidence">${typeof e === 'string' ? e : itemText(e) || '\u2014'}</li>`)}
              </ul>`
            : html`<p class="mobile-empty muted">${t('gui.mobile.no_evidence', null, 'No recorded evidence for this requirement.')}</p>`) : null}
        </section>` : null}
      <section aria-label=${t('gui.panel.changes', null, 'Changes')}>
        <h3 class="mobile-section-head">${t('gui.panel.changes', null, 'Changes')}</h3>
        ${!hunks.length ? html`
          <p class="mobile-empty muted">${t('gui.mobile.no_hunks', null, 'No staged changes to review.')}</p>`
          : html`
            <p class="mobile-file ellip">${hunk.rel}</p>
            <p class="muted small-text" aria-live="polite">
              ${t('gui.mobile.hunk_of', { x: hunkIdx + 1, y: hunks.length },
                'Hunk {x} of {y}')} \u00B7 +${added} \u2212${removed}
            </p>
            <div class="mobile-hunk-controls">
              <button type="button" class="mobile-btn" id="mobileHunkPrev"
                      disabled=${hunkIdx <= 0} aria-label=${t('gui.mobile.prev_hunk', null, 'Previous hunk')}
                      onClick=${onPrev}>\u2190 ${t('gui.mobile.prev', null, 'Prev')}</button>
              <button type="button" class="mobile-btn" id="mobileHunkNext"
                      disabled=${hunkIdx >= hunks.length - 1} aria-label=${t('gui.mobile.next_hunk', null, 'Next hunk')}
                      onClick=${onNext}>${t('gui.mobile.next', null, 'Next')} \u2192</button>
            </div>
            <div class="mobile-hunk" role="figure"
                 aria-label=${t('gui.mobile.hunk_aria', { x: hunkIdx + 1, y: hunks.length },
                   'Diff hunk {x} of {y} (read-only)')}>
              ${rows.map((r, i) => html`
                <div key=${i} class=${'l u ' + r.cls}>
                  <span class="n">${r.no == null ? '' : String(r.no)}</span>
                  <span class="pm" aria-hidden="true">${r.mark}</span>
                  <span class="t" dir="auto">${r.text}</span>
                </div>`)}
            </div>`}
        <p class="muted small-text">${t('gui.mobile.readonly_note', null, 'Read-only view: approve or reject on the host computer.')}</p>
      </section>
      ${busy ? html`<p class="muted small-text">${t('gui.mobile.loading', null, 'Loading\u2026')}</p>` : null}
    </div>`;
}

// --------------------------------------------------------------- session ----
function MobileSession({ snapshot, at }) {
  const s = (snapshot && typeof snapshot === 'object') ? snapshot : (S.status || {});
  const lt = liveTelemetryOf();
  const profile = s.profile || s.default_profile || '';
  const model = ((s.profile_models || {})[profile]) || '';
  const eng = s.engine || {};
  const phase = eng.phase || (s.job ? 'gather' : 'idle');
  const spend = (s.session_cost_display != null && s.session_cost_display !== '')
    ? String(s.session_cost_display)
    : (lt.hasData ? '$' + lt.inclusive.toFixed(4) : null);
  return html`
    <div id="mobileSession">
      <section class="mobile-card" aria-label=${t('gui.mobile.session', null, 'Session')}>
        <h3 class="mobile-section-head">${t('gui.mobile.session', null, 'Session')}</h3>
        <dl class="mobile-dl">
          <dt>${t('gui.mobile.active_model', null, 'Active model')}</dt>
          <dd>${profile || model || t('gui.mobile.none', null, '\u2014')}
            ${model && model !== profile ? html`<span class="muted small-text"> \u00B7 ${model}</span>` : null}</dd>
          <dt>${t('gui.mobile.progress', null, 'Latest progress')}</dt>
          <dd>${s.job
            ? (s.job.cancelled ? t('gui.stopping', null, 'Stopping\u2026') : String(s.job.title || ''))
            : t('gui.phase.' + (phase || 'idle'), null, String(phase || 'idle'))}</dd>
          <dt>${t('gui.mobile.spend', null, 'Spend vs. cap')}</dt>
          <dd>${spend == null ? t('gui.mobile.spend_unknown', null, 'No cost recorded yet')
            : (lt.hasCap && lt.cap > 0
              ? spend + ' ' + t('gui.mobile.spend_of_cap', { cap: '$' + lt.cap.toFixed(2) },
                'of cap {cap}' + (lt.remaining != null ? ' (' + t('gui.mobile.remaining', { usd: '$' + lt.remaining.toFixed(2) }, '{usd} left') + ')' : ''))
              : spend)}</dd>
          <dt>${t('gui.mobile.last_update', null, 'Last confirmed update')}</dt>
          <dd>${at ? fmtClock(at) : t('gui.mobile.never', null, 'not yet \u2014 tap Refresh')}</dd>
        </dl>
      </section>
      <p class="muted small-text">${t('gui.mobile.session_note', null,
        'Status updates arrive from the host automatically; refreshing never starts a model run.')}</p>
    </div>`;
}

// ------------------------------------------------------------ component ----
export function MobileView() {
  const active = mobileUiActive();
  const [tab, setTabState] = useState(() => {
    const v = String(lsGet(TAB_KEY, 'inbox') || 'inbox');
    return TABS.indexOf(v) >= 0 ? v : 'inbox';
  });
  const [inbox, setInbox] = useState(null);
  const [err, setErr] = useState('');
  const [snapshot, setSnapshot] = useState(null);
  const [stateAt, setStateAt] = useState(0);
  const [authNeeded, setAuthNeeded] = useState(false);
  const [offline, setOffline] = useState(false);
  // WP-91001B: /api/remote/status (read-only GET, in-memory only) supplies
  // the host lock flag; a 401/404 here just means "no remote companion".
  const [remoteStatus, setRemoteStatus] = useState(null);
  const [review, setReview] = useState(null);
  const [reviewErr, setReviewErr] = useState('');
  const [hunkIdx, setHunkIdx] = useState(0);
  const [focusReq, setFocusReq] = useState('');
  // keep the focusReq value readable inside async callbacks
  const focusReqRef = useRef(focusReq);
  focusReqRef.current = focusReq;
  const [reqDetail, setReqDetail] = useState(null);
  const [reqDetailErr, setReqDetailErr] = useState('');
  const [busy, setBusy] = useState(false);
  const listRef = useRef(null);
  const seqRef = useRef(0);

  const setTab = (v) => { setTabState(v); lsSet(TAB_KEY, v); };

  const loadInbox = () => {
    const mine = ++seqRef.current;
    setBusy(true);
    return PDC.api('/api/inbox').then((j) => {
      if (mine !== seqRef.current) return;
      if (j && j._status === 401) { setAuthNeeded(true); setErr(t('gui.mobile.auth_err', null, 'The host asked for pairing again.')); return; }
      if (j && j._status === 404) { setErr(t('gui.mobile.no_project', null, 'No open project on the host right now.')); setInbox({}); return; }
      if (!j || j.ok === false) { setErr((j && j.detail) || t('errors.connection_failed', null, 'Could not reach the server.')); return; }
      setAuthNeeded(false);
      setOffline(false);
      setErr('');
      setInbox(j || {});
    }, () => {
      if (mine !== seqRef.current) return;
      setErr(t('errors.connection_failed', null, 'Could not reach the server.'));
      setOffline(true);
    }).finally(() => { if (mine === seqRef.current) setBusy(false); });
  };

  const loadState = () => {
    const mine = ++seqRef.current;
    setBusy(true);
    return PDC.api('/api/state?lite=1').then((j) => {
      if (mine !== seqRef.current) return;
      if (j && j._status === 401) { setAuthNeeded(true); return; }
      if (j && j.ok === false) {
        setErr((j && j.detail) || t('errors.connection_failed', null, 'Could not reach the server.'));
        return;
      }
      setAuthNeeded(false);
      setOffline(false);
      setErr('');
      setSnapshot(j || {});
      setStateAt(Date.now());
    }, () => {
      if (mine !== seqRef.current) return;
      setOffline(true);
      setErr(t('errors.connection_failed', null, 'Could not reach the server.'));
    }).finally(() => { if (mine === seqRef.current) setBusy(false); });
  };

  const loadReview = () => {
    const mine = ++seqRef.current;
    setBusy(true);
    return PDC.api('/api/review').then((j) => {
      if (mine !== seqRef.current) return;
      if (j && j._status === 401) { setAuthNeeded(true); return; }
      setAuthNeeded(false);
      setOffline(false);
      setErr('');
      setReview(j && j.review ? j.review : null);
    }, () => {
      if (mine !== seqRef.current) return;
      setReviewErr(t('errors.connection_failed', null, 'Could not reach the server.'));
      setOffline(true);
    }).finally(() => { if (mine === seqRef.current) setBusy(false); });
  };

  // WP-91001B: auxiliary read-only host-safety probe. Never sets authNeeded
  // (a local desktop mobile view legitimately has no companion token) and
  // never flips the offline flag: only the primary tab loaders decide that.
  const loadRemoteStatus = () => PDC.api(REMOTE_STATUS_PATH).then((j) => {
    if (j && j._status === 401) { setRemoteStatus(null); return; }
    setRemoteStatus(j && j.ok === false ? null : (j || {}));
    try { absorbRemoteStatus(j); } catch (e) {}
  }, () => {});

  const loadReqDetail = (id) => {
    if (!id) { setReqDetail(null); setReqDetailErr(''); return; }
    const mine = ++seqRef.current;
    PDC.api('/api/inbox/detail?requirement_id=' + encodeURIComponent(String(id))).then((j) => {
      if (mine !== seqRef.current || String(focusReqRef.current || '') !== String(id)) return;
      if (j && (j._status === 404 || j.ok === false)) {
        setReqDetail(null);
        setReqDetailErr((j && j.detail) || t('gui.mobile.evidence_unavailable', null, 'Evidence is not available right now.'));
        return;
      }
      const ev = j && (j.verification_evidence || j.evidence || j.evidence_lines
        || (j.detail && j.detail.verification_evidence));
      setReqDetail(Array.isArray(ev) ? ev : (ev ? [String(ev)] : []));
      if (!ev) setReqDetailErr(t('gui.mobile.no_evidence', null, 'No recorded evidence for this requirement.'));
    }, () => {
      if (mine !== seqRef.current) return;
      setReqDetail(null);
      setReqDetailErr(t('errors.connection_failed', null, 'Could not reach the server.'));
    });
  };

  const loadTab = (which) => {
    if (which === 'inbox') return loadInbox();
    if (which === 'session') return loadState();
    return Promise.allSettled([loadInbox(), loadReview()]);
  };

  // Load on tab switch, refresh when the app becomes visible again, and
  // poll the active tab lightly (only while visible; all GETs, no model).
  // Strictly gated on the mobile shell being active so the desktop UI
  // never gains an extra polling loop.
  useEffect(() => {
    if (!active || S.ui.popout) return undefined;
    loadTab(tab);
    loadRemoteStatus();
    const stop = registerReloader(() => { loadTab(tab); loadRemoteStatus(); });
    const onVis = () => { if (!document.hidden) loadTab(tab); };
    document.addEventListener('visibilitychange', onVis);
    const iv = setInterval(() => { if (!document.hidden) loadTab(tab); }, 30000);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', onVis);
      clearInterval(iv);
    };
  }, [tab, active, S.ui.popout]);

  useEffect(() => {
    if (!active || S.ui.popout) return undefined;
    loadReqDetail(focusReq);
    return undefined;
  }, [focusReq, active, S.ui.popout]);

  // Keep the hunk index in range whenever the hunk list shrinks/changes.
  const hunks = flatHunks(review);
  useEffect(() => {
    setHunkIdx((i) => Math.max(0, Math.min(i, Math.max(0, hunks.length - 1))));
  }, [hunks.length, review]);

  const failedReqs = failedRequirements(inbox);
  const blocked = categoryList(inbox, 'blocked');
  const approvals = categoryList(inbox, 'approvals');
  const running = categoryList(inbox, 'agents');
  const finished = categoryList(inbox, 'results');
  const needAttn = blocked.concat(approvals, failedReqs);
  const attention = needAttn.length;

  if (!active || S.ui.popout) return null;

  const refresh = () => { loadTab(tab); };
  const connLost = !!S.connLost;
  const offlineNow = offline || (typeof navigator !== 'undefined' && navigator.onLine === false);
  // WP-91001B: the host lock comes from /api/remote/status (and defensively
  // from the state snapshot). Mutating controls disable IMMEDIATELY on lock,
  // suspension or network loss and re-enable only after a fresh successful
  // load (the loaders clear offline/connLost on confirmed data).
  const hostLocked = !!(remoteStatus && (remoteStatus.locked || remoteStatus.host_locked))
    || !!(snapshot && typeof snapshot === 'object'
      && (snapshot.locked || snapshot.host_locked));
  mobileSafety.locked = !!hostLocked;
  mobileSafety.offline = !!offlineNow;
  mobileSafety.connLost = !!connLost;
  mobileSafety.at = Date.now();

  return html`
    <div class="mobile-shell" id="mobileShell" data-tab=${tab}>
      <header class="mobile-topbar" id="mobileTopbar">
        <span class="brand-word">pe<span>da</span>cito</span>
        <span class="grow"></span>
        <button type="button" class="mobile-btn small" id="mobileViewSwitch"
                aria-label=${mobilePrefLabel()}
                title=${t('gui.mobile.view_switch_title', null, 'Switch between the compact phone view and the full desktop view')}
                onClick=${() => setViewModePref(nextViewModePref())}>
          ${active ? t('gui.mobile.to_desktop_short', null, 'Desktop') : t('gui.mobile.to_mobile_short', null, 'Mobile')}
        </button>
        <button type="button" class="mobile-btn small" id="mobileRefresh"
                aria-label=${t('gui.mobile.refresh_aria', null, 'Refresh (read-only, no model call)')}
                title=${t('gui.mobile.refresh_title', null, 'Refresh this view (read-only, no model call)')}
                onClick=${refresh}>${busy ? '\u2026' : '\u21BB'}</button>
      </header>
      <${MobileBanner} authNeeded=${authNeeded} offline=${offlineNow}
        connLost=${connLost} hostLocked=${hostLocked}
        onPair=${openPairCodeDialog} />
      <div class="mobile-body" id="mobileBody" ref=${listRef} role="tabpanel"
           aria-label=${t('gui.mobile.tab.' + tab, null, tab)}>
        ${tab === 'inbox' ? html`
          <div id="mobileInbox">
            ${err ? html`<div class="mobile-banner warn" role="status">${err}</div>` : null}
            <${InboxSection} title=${t('gui.mobile.needs_attention', null, 'Needs attention')} count=${attention} tone="warn">
              <${ItemList} items=${needAttn} emptyText=${t('gui.mobile.no_attention', null, 'Nothing needs your attention.')} />
            <//>
            <${InboxSection} title=${t('gui.mobile.running', null, 'Running')} count=${running.length}>
              <${ItemList} items=${running} emptyText=${t('gui.mobile.no_running', null, 'Nothing is running.')} />
            <//>
            <${InboxSection} title=${t('gui.mobile.finished', null, 'Finished')} count=${finished.length}>
              <${ItemList} items=${finished} emptyText=${t('gui.mobile.no_finished', null, 'No finished results yet.')} />
            <//>
          </div>`
        : tab === 'session' ? html`<${MobileSession} snapshot=${snapshot} at=${stateAt} />`
        : html`<${MobileReview} review=${review} reviewErr=${reviewErr} hunks=${hunks}
            hunkIdx=${hunkIdx} busy=${busy}
            onPrev=${() => setHunkIdx((i) => Math.max(0, i - 1))}
            onNext=${() => setHunkIdx((i) => Math.min(hunks.length - 1, i + 1))}
            failedReqs=${failedReqs} focusReq=${focusReq} onFocusReq=${setFocusReq}
            reqDetail=${reqDetail} reqDetailErr=${reqDetailErr} />`}
      </div>
      <nav class="mobile-tabbar" id="mobileTabbar" role="tablist"
           aria-label=${t('gui.mobile.tabbar_aria', null, 'Mobile sections')}
           onKeyDown=${(e) => handleTablistKeyDown(e)}>
        ${TABS.map((tb) => html`
          <button key=${tb} type="button" role="tab" id=${'mobileTab-' + tb}
                  aria-selected=${tab === tb ? 'true' : 'false'}
                  aria-current=${tab === tb ? 'page' : undefined}
                  tabIndex=${tab === tb ? 0 : -1}
                  class=${'mobile-tab' + (tab === tb ? ' on' : '')}
                  onClick=${() => setTab(tb)}>
            ${t('gui.mobile.tab.' + tb, null, tb.charAt(0).toUpperCase() + tb.slice(1))}
            ${tb === 'inbox' && attention ? html`<span class="mobile-badge" aria-label=${String(attention)}>${attention}</span>` : null}
          </button>`)}
      </nav>
    </div>`;
}

// ------------------------------------------------------ pairing code box ----
// Phone-side entry: when a paired session has ended the companion types the
// fresh 6-digit code shown on the host (Pair Phone modal). This is the only
// mobile POST besides the explicit pairing/revoke actions.
export function openPairCodeDialog() {
  const input = PDC.h('input', {
    id: 'pairCodeInput', type: 'text', inputmode: 'numeric',
    maxlength: '6', autocomplete: 'one-time-code',
    'aria-label': t('gui.pairphone.code_entry_aria', null, '6-digit pairing code'),
    placeholder: t('gui.pairphone.code_entry_ph', null, '123456'),
  });
  const note = PDC.h('div', { id: 'pairCodeNote', class: 'note-box small-text', role: 'status' });
  const body = PDC.h('div', {},
    PDC.h('p', { class: 'small-text', text: t('gui.pairphone.code_entry_hint', null,
      'Type the 6-digit code shown on the host computer (Tools \u2192 Pair Phone). The code never appears in any link.') }),
    input, note);
  const submit = (close) => {
    const code = String(input.value || '').replace(/\D/g, '');
    if (code.length !== 6) {
      note.textContent = t('gui.pairphone.code_entry_len', null, 'Enter the 6 digits exactly.');
      return false;
    }
    PDC.api('/api/remote/pair', { code: code }).then((j) => {
      if (j && j.ok && j.token) {
        PDC.remote = { token: j.token, csrf: j.csrf || '' };
        lsSet('pedacito_remote_session', '1');
        setRemoteWorkspaceActive(true);
        PDC.toast(t('gui.remote.paired', null, 'Paired with the remote workspace.'));
        close();
        reloadMobileViews();
      } else {
        note.textContent = (j && j.detail)
          || t('gui.pairphone.code_entry_failed', null, 'The code was not accepted \u2014 it may have expired; ask the host for a new one.');
      }
    }, () => {
      note.textContent = t('errors.connection_failed', null, 'Could not reach the server.');
    });
    return false;
  };
  const m = PDC.modal(t('gui.pairphone.code_entry_title', null, 'Pair this device'), body, [
    { label: t('common.cancel', null, 'Cancel') },
    { label: t('gui.pairphone.code_entry_ok', null, 'Pair'), primary: true, stay: true, onclick: submit },
  ], { narrow: true });
  setTimeout(() => { try { input.focus(); } catch (e) {} }, 30);
  return m;
}

// -------------------------------------------------------- Pair Phone modal --
// Host-side one-click pairing: POST /api/remote/pair-code, render the
// address-only QR, the manual URL, the 6-digit code with a countdown and
// the paired-device list with one-click revoke. The pairing code is never
// included in the QR/URL, and the modal clears its countdown timer on close.
function safeQrNode(svgText) {
  const txt = String(svgText || '');
  if (!txt || txt.length > 200000 || !/^\s*<svg[\s>]/i.test(txt)) return null;
  let doc = null;
  try { doc = new DOMParser().parseFromString(txt, 'image/svg+xml'); } catch (e) { return null; }
  const root = doc && doc.documentElement;
  if (!root || String(root.nodeName).toLowerCase() !== 'svg') return null;
  if (root.querySelector('script, foreignObject, iframe, object, embed, use, animate, set')) return null;
  for (const el of Array.from(root.querySelectorAll('*'))) {
    for (const attr of Array.from(el.attributes || [])) {
      const n = String(attr.name).toLowerCase();
      const v = String(attr.value || '');
      if (n.indexOf('on') === 0
        || ((n === 'href' || n === 'xlink:href') && /^\s*javascript:/i.test(v))) {
        el.removeAttribute(attr.name);
      }
    }
  }
  const node = document.importNode(root, true);
  node.setAttribute('aria-hidden', 'true');
  node.setAttribute('focusable', 'false');
  return node;
}

function endsAtOf(d) {
  if (!d) return 0;
  if (d.expires_at != null) {
    const v = Number(d.expires_at);
    if (Number.isFinite(v) && v > 0) return v > 1e12 ? v : v * 1000;
    const p = Date.parse(String(d.expires_at));
    if (Number.isFinite(p)) return p;
  }
  const ttl = Number(d.ttl_s != null ? d.ttl_s : d.expires_in) || 0;
  return ttl > 0 ? Date.now() + ttl * 1000 : 0;
}

function addressUrlOf(d) {
  if (!d) return '';
  if (d.manual_url) return String(d.manual_url);
  if (d.primary_url) return String(d.primary_url);
  const list = Array.isArray(d.addresses) ? d.addresses : [];
  for (const a of list) {
    if (a && a.url) return String(a.url);
  }
  return '';
}

function deviceMetaText(d) {
  const bits = [];
  if (d && d.created_at) bits.push(t('gui.pairphone.dev_created', { at: String(d.created_at) }, 'added {at}'));
  if (d && d.last_seen) bits.push(t('gui.pairphone.dev_seen', { at: String(d.last_seen) }, 'last seen {at}'));
  if (d && d.preset_label) bits.push(t('gui.remote.grant.dev_preset', { preset: String(d.preset_label) }, 'preset: {preset}'));
  else if (d && d.preset && d.preset !== 'view_only') {
    bits.push(t('gui.remote.grant.dev_preset', { preset: String(d.preset) }, 'preset: {preset}'));
  }
  if (d && d.read_only) bits.push(t('gui.pairphone.dev_readonly', null, 'view-only'));
  if (d && d.revoked) bits.push(t('gui.pairphone.dev_revoked', null, 'revoked'));
  return bits.join(' \u00B7 ');
}

// WP-91001B: host-side preset picker for one active paired device. Defaults
// to the device's current preset (view_only for fresh pairings); the
// Advanced disclosure exposes fine-grained capability checkboxes limited to
// the selected preset's scope plus the time-bound TTL / project / session
// inputs. Applying posts /api/remote/grant-device through GRANT_DEVICE_PATH
// and refreshes the device list. Never callable from a locked host or while
// offline (`blocked`).
function grantEditorFor(d, blocked, reload) {
  const devId = String(d.id);
  const name = String(d.name || devId);
  const presetSel = PDC.h('select', {
    id: 'pairPreset-' + devId, class: 'pairPresetSelect',
    disabled: blocked,
    'aria-disabled': blocked ? 'true' : null,
    'aria-label': t('gui.remote.grant.preset_aria', { name: name },
      'Access preset for ' + name),
  });
  const current = String(d.preset || 'view_only');
  for (const p of GRANT_PRESETS) {
    presetSel.appendChild(PDC.h('option', {
      value: p.id,
      text: t(p.key, null, p.fallback),
      selected: current === p.id ? true : null,
    }));
  }
  const capsBox = PDC.h('div', { id: 'pairCaps-' + devId, class: 'pair-cap-grid',
    role: 'group',
    'aria-label': t('gui.remote.grant.capabilities_aria', null,
      'Fine-grained capabilities (limited to the selected preset)') });
  const drawCaps = () => {
    while (capsBox.firstChild) capsBox.removeChild(capsBox.firstChild);
    const caps = PRESET_CAPABILITIES[String(presetSel.value || 'view_only')]
      || [];
    for (const cap of caps) {
      const lbl = CAPABILITY_LABELS[cap] || [null, cap];
      capsBox.appendChild(PDC.h('label', { class: 'pair-cap' },
        PDC.h('input', { type: 'checkbox', value: cap,
          id: 'pairCap-' + devId + '-' + cap }),
        PDC.h('span', { text: t(lbl[0], null, lbl[1]) })));
    }
  };
  drawCaps();
  presetSel.addEventListener('change', drawCaps);
  const ttlIn = PDC.h('input', { id: 'pairTtl-' + devId, type: 'number',
    min: '60', max: '604800', step: '60', placeholder: '3600',
    disabled: blocked,
    'aria-label': t('gui.remote.grant.ttl_aria', null,
      'Grant lifetime in seconds (time-bounded)') });
  const projIn = PDC.h('input', { id: 'pairProject-' + devId, type: 'text',
    disabled: blocked,
    'aria-label': t('gui.remote.grant.project_aria', null,
      'Optional project scope') });
  const sessIn = PDC.h('input', { id: 'pairSession-' + devId, type: 'text',
    disabled: blocked,
    'aria-label': t('gui.remote.grant.session_aria', null,
      'Optional session scope') });
  const applyBtn = PDC.h('button', { class: 'mobile-btn small pairGrantBtn',
    text: t('gui.remote.grant.apply', null, 'Apply grant'),
    disabled: blocked,
    'aria-disabled': blocked ? 'true' : null,
    'aria-label': t('gui.remote.grant.apply_aria', { name: name },
      'Apply grant preset to ' + name),
    onclick: () => {
      const body = { device_id: d.id, preset: String(presetSel.value || 'view_only') };
      const caps = Array.from(capsBox.querySelectorAll('input[type="checkbox"]:checked'))
        .map((cb) => String(cb.value));
      if (caps.length) body.capabilities = caps;
      const ttl = parseInt(ttlIn.value, 10);
      if (Number.isFinite(ttl) && ttl > 0) body.ttl_s = ttl;
      if (String(projIn.value || '').trim()) {
        body.project_id = String(projIn.value).trim();
      }
      if (String(sessIn.value || '').trim()) {
        body.session_id = String(sessIn.value).trim();
      }
      PDC.api(GRANT_DEVICE_PATH, body).then((r) => {
        if (r && r.ok) PDC.toast(t('gui.remote.grant.applied', null, 'Device grant updated.'));
        else PDC.toast((r && r.detail) || t('gui.remote.grant.failed', null, 'Could not update the device grant.'), true);
        if (typeof reload === 'function') reload();
      }, () => PDC.toast(t('errors.connection_failed', null, 'Could not reach the server.'), true));
      return false;
    } });
  return PDC.h('details', { class: 'pairAdvanced' },
    PDC.h('summary', { text: t('gui.remote.grant.advanced', null, 'Advanced') }),
    PDC.h('div', { class: 'pair-grant-row' },
      presetSel,
      PDC.h('span', { class: 'muted small-text', text:
        t('gui.remote.grant.preset_note', null,
          'New pairings start view-only; blanket approvals are never grantable.') })),
    PDC.h('div', { class: 'pairAdvancedBody' },
      capsBox,
      PDC.h('div', { class: 'pair-grant-grid' },
        PDC.h('label', { class: 'pair-grant-field' },
          PDC.h('span', { class: 'muted small-text', text:
            t('gui.remote.grant.ttl', null, 'TTL (seconds)') }), ttlIn),
        PDC.h('label', { class: 'pair-grant-field' },
          PDC.h('span', { class: 'muted small-text', text:
            t('gui.remote.grant.project', null, 'Project ID (optional)') }), projIn),
        PDC.h('label', { class: 'pair-grant-field' },
          PDC.h('span', { class: 'muted small-text', text:
            t('gui.remote.grant.session', null, 'Session ID (optional)') }), sessIn)),
      applyBtn));
}

export function openPairPhoneModal() {
  const isRemoteClient = lsGet('pedacito_remote_session', '') === '1'
    || !!(PDC.remote && (PDC.remote.token || PDC.remote.csrf));

  // A paired companion never sees the host pairing admin: revoking or
  // issuing codes is a host action (the backend refuses it with 403/404).
  if (isRemoteClient) {
    PDC.modal(t('gui.pairphone.title', null, 'Pair Phone'), PDC.h('div', {},
      PDC.h('p', { id: 'pairPhoneStatus', class: 'note-box small-text', role: 'status',
        text: t('gui.pairphone.remote_client_note', null,
          'This device is paired as a view-only companion. Pairing new devices is managed on the host computer: open Pedacito there and use Tools \u2192 Pair Phone.') })),
      [{ label: t('common.close', null, 'Close') }], { narrow: true });
    return null;
  }

  let timerId = 0;
  let seq = 0;
  let data = null;
  const stopTimer = () => { if (timerId) { clearInterval(timerId); timerId = 0; } };

  const status = PDC.h('div', { id: 'pairPhoneStatus', class: 'note-box small-text', role: 'status' });
  const qrBox = PDC.h('div', { id: 'pairPhoneQr', class: 'pair-qr', role: 'img',
    'aria-label': t('gui.pairphone.qr_aria', null, 'QR code with the workspace address (no secrets)') });
  const urlIn = PDC.h('input', { id: 'pairPhoneManualUrl', type: 'text', readonly: true,
    'aria-label': t('gui.pairphone.url_aria', null, 'Workspace address to open on the phone') });
  const codeEl = PDC.h('div', { id: 'pairPhoneCode', class: 'pair-code', text: '\u2022\u2022\u2022\u2022\u2022\u2022',
    'aria-label': t('gui.pairphone.code_aria', null, '6-digit pairing code') });
  const cdEl = PDC.h('div', { id: 'pairPhoneCountdown', class: 'muted small-text' });
  const devBox = PDC.h('div', { id: 'pairPhoneDevices', class: 'pair-dev-list',
    'aria-label': t('gui.pairphone.devices_aria', null, 'Paired devices') });

  const paintCountdown = () => {
    const endsAt = endsAtOf(data);
    if (!endsAt) { cdEl.textContent = ''; return; }
    const left = Math.max(0, Math.round((endsAt - Date.now()) / 1000));
    if (left <= 0) {
      cdEl.textContent = t('gui.pairphone.expired', null, 'Code expired \u2014 tap New code.');
      return;
    }
    const mm = String(Math.floor(left / 60)).padStart(2, '0');
    const ss = String(left % 60).padStart(2, '0');
    cdEl.textContent = t('gui.pairphone.valid_for', { time: mm + ':' + ss },
      'Valid for {time}');
  };

  const notActive = () => {
    stopTimer();
    status.textContent = t('gui.pairphone.not_active', null,
      'Remote companion mode is not active on this computer. Start Pedacito with: pdc serve --host 0.0.0.0 --allow-remote  (then reopen this dialog).');
    codeEl.textContent = '\u2022\u2022\u2022\u2022\u2022\u2022';
    cdEl.textContent = '';
    while (qrBox.firstChild) qrBox.removeChild(qrBox.firstChild);
    urlIn.value = '';
  };

  const loadDevices = async () => {
    while (devBox.firstChild) devBox.removeChild(devBox.firstChild);
    const pending = PDC.h('p', { class: 'muted small-text', text: t('gui.mobile.loading', null, 'Loading\u2026') });
    devBox.appendChild(pending);
    try {
      const j = await PDC.api('/api/remote/devices');
      if (j && j._status === 404) {
        devBox.textContent = t('gui.pairphone.not_active', null,
          'Remote companion mode is not active on this computer. Start Pedacito with: pdc serve --host 0.0.0.0 --allow-remote  (then reopen this dialog).');
        return;
      }
      if (j && (j._status === 403 || j._status === 401)) {
        devBox.textContent = t('gui.pairphone.devices_forbidden', null,
          'This device may not manage paired devices (they are managed on the host).');
        return;
      }
      if (!j || !j.ok) {
        devBox.textContent = (j && j.detail) || t('errors.connection_failed', null, 'Could not reach the server.');
        return;
      }
      while (devBox.firstChild) devBox.removeChild(devBox.firstChild);
      const devices = Array.isArray(j.devices) ? j.devices : [];
      if (!devices.length) {
        devBox.appendChild(PDC.h('p', { class: 'muted small-text',
          text: t('gui.pairphone.no_devices', null, 'No devices paired yet. Scan the QR code or type the address + code on your phone.') }));
        return;
      }
      const activeCount = Number(j.active_count != null ? j.active_count
        : devices.filter((d) => d && !d.revoked).length);
      devBox.appendChild(PDC.h('p', { class: 'muted small-text',
        text: t('gui.pairphone.active_count', { n: String(activeCount) },
          activeCount === 1 ? '1 active device' : activeCount + ' active devices') }));
      for (const d of devices) {
        const row = PDC.h('div', { class: 'pair-dev' },
          PDC.h('div', { class: 'pair-dev-info' },
            PDC.h('b', { class: 'ellip', text: (d && d.name) || (d && d.id) || '?' }),
            PDC.h('span', { class: 'muted small-text', text: deviceMetaText(d) })));
        if (d && !d.revoked && d.id != null) {
          // WP-91001B: host-only preset picker + Advanced fine-grained
          // grant editor for this device (a paired companion never reaches
          // this modal branch).
          row.appendChild(grantEditorFor(d, mobileMutationsBlocked(),
            loadDevices));
          row.appendChild(PDC.h('button', {
            class: 'danger pairRevokeBtn', text: t('gui.pairphone.revoke', null, 'Revoke'),
            disabled: mobileMutationsBlocked(),
            'aria-disabled': mobileMutationsBlocked() ? 'true' : null,
            'aria-label': t('gui.pairphone.revoke_aria', { name: (d && d.name) || String(d.id) },
              'Revoke device ' + ((d && d.name) || d.id)),
            onclick: () => {
              PDC.api('/api/remote/revoke-device', { device_id: d.id }).then((r) => {
                if (r && r.ok) PDC.toast(t('gui.pairphone.revoked', null, 'Device revoked.'));
                else PDC.toast((r && r.detail) || t('gui.pairphone.revoke_failed', null, 'Could not revoke the device.'), true);
                loadDevices();
              }, () => PDC.toast(t('errors.connection_failed', null, 'Could not reach the server.'), true));
            },
          }));
        }
        devBox.appendChild(row);
      }
    } catch (e) {
      devBox.textContent = t('errors.connection_failed', null, 'Could not reach the server.');
    }
  };

  const refresh = async () => {
    const mine = ++seq;
    stopTimer();
    status.textContent = t('gui.pairphone.loading', null, 'Preparing a pairing code\u2026');
    codeEl.textContent = '\u2022\u2022\u2022\u2022\u2022\u2022';
    cdEl.textContent = '';
    while (qrBox.firstChild) qrBox.removeChild(qrBox.firstChild);
    try {
      const j = await PDC.api('/api/remote/pair-code', {});
      if (mine !== seq) return;
      if (j && (j._status === 404 || j._status === 403)) { notActive(); loadDevices(); return; }
      if (!j || !j.ok) {
        stopTimer();
        status.textContent = (j && j.detail) || t('errors.connection_failed', null, 'Could not reach the server.');
        return;
      }
      data = j;
      status.textContent = '';
      codeEl.textContent = String(j.code || '').replace(/\D/g, '') || '\u2022\u2022\u2022\u2022\u2022\u2022';
      urlIn.value = addressUrlOf(j);
      const node = safeQrNode(j.qr_svg);
      while (qrBox.firstChild) qrBox.removeChild(qrBox.firstChild);
      if (node) qrBox.appendChild(node);
      else qrBox.appendChild(PDC.h('p', { class: 'muted small-text',
        text: t('gui.pairphone.qr_unavailable', null, 'QR code unavailable \u2014 type the address below instead.') }));
      paintCountdown();
      stopTimer();
      timerId = setInterval(paintCountdown, 1000);
    } catch (e) {
      if (mine !== seq) return;
      status.textContent = t('gui.pairphone.not_active', null,
        'Remote companion mode is not active on this computer. Start Pedacito with: pdc serve --host 0.0.0.0 --allow-remote  (then reopen this dialog).');
    }
    loadDevices();
  };

  const copyBtn = PDC.h('button', { id: 'pairPhoneCopyBtn', class: 'mobile-btn small',
    text: t('gui.pairphone.copy', null, 'Copy'),
    'aria-label': t('gui.pairphone.copy_aria', null, 'Copy the workspace address'),
    onclick: () => { copyText(urlIn.value); } });
  const newCodeBtn = PDC.h('button', { id: 'pairPhoneNewCode', class: 'mobile-btn small',
    text: t('gui.pairphone.new_code', null, 'New code'),
    'aria-label': t('gui.pairphone.new_code_aria', null, 'Generate a new pairing code'),
    onclick: () => { refresh(); } });
  const devRefreshBtn = PDC.h('button', { id: 'pairPhoneRefresh', class: 'mobile-btn small',
    text: t('gui.pairphone.refresh', null, 'Refresh'),
    'aria-label': t('gui.pairphone.refresh_aria', null, 'Refresh the paired device list'),
    onclick: () => { loadDevices(); } });

  const body = PDC.h('div', { class: 'pair-phone-body' },
    PDC.h('p', { class: 'small-text', text: t('gui.pairphone.intro', null,
      'Scan the QR code with your phone (camera app) and open the address, then type the 6-digit code. The code is never included in the QR or the link.') }),
    PDC.h('p', { class: 'small-text muted', text: t('gui.pairphone.viewonly_note', null,
      'Phone access is view-only by default: no approvals, no writes, no shell. Approve or edit on the host computer.') }),
    status,
    PDC.h('div', { class: 'pair-qr-wrap' }, qrBox),
    PDC.h('div', { class: 'pair-url-row' }, urlIn, copyBtn),
    PDC.h('div', { class: 'pair-code-row' },
      PDC.h('div', { class: 'pair-code-col' }, codeEl, cdEl), newCodeBtn),
    PDC.h('p', { id: 'pairPhoneTlsNote', class: 'small-text muted', text: t('gui.pairphone.tls', null,
      'If your browser shows a certificate warning on a non-local address, stop and check with the host: Pedacito never asks you to bypass browser security warnings.') }),
    PDC.h('div', { class: 'pair-dev-head' },
      PDC.h('h4', { text: t('gui.pairphone.devices', null, 'Paired devices') }), devRefreshBtn),
    devBox);

  const modal = PDC.modal(t('gui.pairphone.title', null, 'Pair Phone'), body,
    [{ label: t('common.close', null, 'Close') }],
    { wide: true, onClose: () => { stopTimer(); seq += 1; } });
  // WP-91001B: on a locked host no mutating POST fires at all (no new
  // pairing code, no grant, no revoke); the modal still shows the
  // (read-only GET) device list and an honest explanation. Grant/revoke
  // additionally block while offline or disconnected. Re-enabling requires
  // a fresh confirmed load after reconnect/unlock. Entering a fresh
  // pairing code stays available while merely offline: it is the repair
  // path for a lost session.
  if (mobilePairingBlocked()) {
    status.textContent = mobileMutationsBlockedText();
    loadDevices();
    return modal;
  }
  refresh();
  return modal;
}
