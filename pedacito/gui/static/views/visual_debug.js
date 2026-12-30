// pedacito gui view -- WP-9903 On-Demand Visual Debugging modal.
//
// Opened ONLY from the Command Palette (Ctrl/Cmd+K) or the Tools/Project menu
// dropdowns -- zero buttons, banners or clutter on the default fresh-install
// coding screen (Invariant 7). Talks to the backend-backed visual-debugging
// routes: /api/visual/capture, /api/visual/replay and the explicit
// preview + consent-gated /api/visual/outbound/dispatch flow (declining the
// consent checkbox makes ZERO outbound calls).
//
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, render, useEffect, useRef, useState } from '../vendor.js';
import { PDC, S, h } from '../app.js';

function t(key, vars, fb) {
  return PDC.t('gui.visual.' + key, vars, fb);
}

const VIEWPORT_RE = /^\d{2,5}\s*[xX*]\s*\d{2,5}$/;

function viewportOrDefault(v) {
  const s = String(v || '').trim();
  if (!VIEWPORT_RE.test(s)) return '1280x800';
  const m = s.match(/(\d+)\s*[xX*]\s*(\d+)/);
  return m ? (m[1] + 'x' + m[2]) : '1280x800';
}

// Best-effort default capture URL from the live runner preview target, if one
// is loaded; otherwise blank (the user types one).
function defaultUrl() {
  try {
    const ws = S.ws || {};
    if (ws.runPage) {
      const src = '/api/runner/preview/' + String(ws.runPage).split('/')
        .map(encodeURIComponent).join('/') + '?v=' + (ws.runRev || 0);
      return window.location.origin + src;
    }
  } catch (e) {}
  return '';
}

// Screenshot fields may arrive as a bare base64 string or an object.
function shotSrc(shot) {
  if (!shot) return '';
  if (typeof shot === 'string') return 'data:image/png;base64,' + shot;
  const b64 = shot.png_base64 || shot.base64 || '';
  return b64 ? 'data:image/png;base64,' + b64 : '';
}

function jsonBlock(v) {
  try { return JSON.stringify(v, null, 2); } catch (e) { return String(v); }
}

function fmtBox(box) {
  if (!box || typeof box !== 'object') return '\u2014';
  const w = box.width != null ? box.width : (box.w != null ? box.w : null);
  const hgt = box.height != null ? box.height : (box.h != null ? box.h : null);
  const x = box.x != null ? box.x : (box.left != null ? box.left : '?');
  const y = box.y != null ? box.y : (box.top != null ? box.top : '?');
  if (w == null || hgt == null) return jsonBlock(box);
  return `${w}\u00D7${hgt} @ (${x}, ${y})`;
}

function errList(items, emptyLabel) {
  const rows = Array.isArray(items) ? items : (items ? [items] : []);
  if (!rows.length) return html`<div class="tip">${emptyLabel}</div>`;
  return html`<ul class="vd-list">${rows.slice(0, 24).map((row, i) => html`
    <li key=${i} class="mono vd-err-item">${typeof row === 'string' ? row : jsonBlock(row)}</li>`)}</ul>`;
}

function VisualDebugView(props) {
  const init = (props && props.initial) || {};
  const [url, setUrl] = useState(() => String(init.url || defaultUrl()));
  const [selector, setSelector] = useState(() => String(init.selector || ''));
  const [vp, setVp] = useState(() => viewportOrDefault(init.viewport || '1280x800'));
  const [vpPreset, setVpPreset] = useState('desktop');
  const [actions, setActions] = useState('');
  const [busy, setBusy] = useState('');
  const [err, setErr] = useState('');
  const [capture, setCapture] = useState(null);
  const [preview, setPreview] = useState(null);
  const [consent, setConsent] = useState(false);
  const [declined, setDeclined] = useState(false);
  const [sent, setSent] = useState(null);
  const [replay, setReplay] = useState(null);
  const urlRef = useRef(null);

  useEffect(() => {
    const inp = urlRef.current;
    if (inp && inp.isConnected) {
      setTimeout(() => { try { inp.focus({ preventScroll: true }); } catch (e) {} }, 30);
    }
  }, []);

  const onVpPreset = (id) => {
    setVpPreset(id);
    if (id === 'desktop') setVp('1280x800');
    else if (id === 'mobile') setVp('320x640');
  };

  const resetOutbound = () => { setPreview(null); setConsent(false); setDeclined(false); setSent(null); };

  const doCapture = () => {
    const u = String(url || '').trim();
    const sel = String(selector || '').trim();
    if (!u) { setErr(t('need_url', null, 'Enter a URL to capture.')); return; }
    if (!sel) { setErr(t('need_selector', null, 'Enter a CSS selector for the element to capture.')); return; }
    setErr(''); setBusy('capture');
    const body = { url: u, selector: sel, viewport: viewportOrDefault(vp) };
    const act = String(actions || '').trim();
    if (act) body.actions = act;
    PDC.api('/api/visual/capture', body).then((j) => {
      setBusy('');
      if (j && j.ok && j.capture) {
        setCapture(j.capture);
        resetOutbound();
        setReplay(null);
      } else {
        setErr((j && j.detail) ? String(j.detail) : t('error', null, 'Capture failed.'));
      }
    }, () => { setBusy(''); setErr(t('error', null, 'Capture failed.')); });
  };

  const doPreview = () => {
    if (!capture) return;
    setErr(''); setBusy('preview');
    PDC.api('/api/visual/outbound/preview', { capture: capture }).then((j) => {
      setBusy('');
      if (j && j.ok && j.preview) {
        setPreview(j.preview);
        setSent(null);
        setDeclined(false);
      } else {
        setErr((j && j.detail) ? String(j.detail) : t('outbound_error', null, 'Outbound preview failed.'));
      }
    }, () => { setBusy(''); setErr(t('outbound_error', null, 'Outbound preview failed.')); });
  };

  const onConsentChange = (checked) => {
    setConsent(!!checked);
    if (!checked && preview && preview.token) {
      // Explicit decline: show the declined state. No dispatch call is made.
      setDeclined(true);
      setSent(null);
    } else if (checked) {
      setDeclined(false);
    }
  };

  const doSend = () => {
    if (!preview || !preview.token) { setErr(t('preview_first', null, 'Run the outbound preview first.')); return; }
    if (!consent) {
      // Declined: ZERO network calls.
      setDeclined(true);
      setErr(t('declined', null, 'Declined \u2014 nothing was sent.'));
      return;
    }
    setErr(''); setBusy('send');
    PDC.api('/api/visual/outbound/dispatch', {
      token: preview.token, consent: true, payload_sha256: preview.payload_sha256 || '',
    }).then((j) => {
      setBusy('');
      if (j && j.ok) {
        setSent(j);
        setDeclined(false);
      } else {
        setErr((j && j.detail) ? String(j.detail) : t('outbound_error', null, 'Outbound dispatch failed.'));
      }
    }, () => { setBusy(''); setErr(t('outbound_error', null, 'Outbound dispatch failed.')); });
  };

  const doReplay = () => {
    if (!capture) return;
    setErr(''); setBusy('replay');
    const body = { capture: capture, viewport: viewportOrDefault(vp) };
    const sel = String(selector || '').trim();
    if (sel) body.selector = sel;
    PDC.api('/api/visual/replay', body).then((j) => {
      setBusy('');
      if (j && j.ok) setReplay(j);
      else setErr((j && j.detail) ? String(j.detail) : t('error', null, 'Replay failed.'));
    }, () => { setBusy(''); setErr(t('error', null, 'Replay failed.')); });
  };

  const el = (capture && capture.element) || {};
  const box = el.bounding_box || null;
  const geo = (capture && capture.viewport_geometry) || null;
  const styles = el.computed_styles || {};
  const styleKeys = Object.keys(styles || {}).sort();
  const shot = (capture && capture.screenshot) || {};
  const overflow = (capture && capture.overflow) || null;

  const comp = (replay && (replay.comparison || replay)) || {};
  const afterReplay = (replay && replay.after) || {};
  const afterShot = (replay && replay.comparison && replay.comparison.screenshots)
    ? replay.comparison.screenshots : {};
  const afterImg = shotSrc(afterShot.after || afterShot.replay || afterShot.png_base64)
    || shotSrc(afterReplay.screenshot);
  const beforeImg = shotSrc(capture && capture.screenshot);

  const sendEnabled = !!(preview && preview.token && consent) && !busy;

  return html`
    <div class="vd" id="visualDebugView">
      <div class="vd-form">
        <label class="vd-field">
          <span>${t('url', null, 'URL')}</span>
          <input type="text" class="grow mono" ref=${urlRef} value=${url}
                 placeholder=${t('url_placeholder', null, 'https://localhost:8000/page')}
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => setUrl(e.target.value)} />
        </label>
        <label class="vd-field">
          <span>${t('selector', null, 'Element selector')}</span>
          <input type="text" class="grow mono" value=${selector}
                 placeholder=${t('selector_placeholder', null, '#app .sidebar')}
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => setSelector(e.target.value)} />
        </label>
        <div class="vd-field">
          <span>${t('viewport', null, 'Viewport')}</span>
          <div class="row gap">
            <select value=${vpPreset} onchange=${(e) => onVpPreset(e.target.value)}
                    title=${t('viewport', null, 'Viewport')}>
              <option value="desktop">${t('viewport_desktop', null, 'Desktop (1280\u00D7800)')}</option>
              <option value="mobile">${t('viewport_mobile', null, 'Mobile (320\u00D7640)')}</option>
              <option value="custom">${t('viewport', null, 'Viewport')}</option>
            </select>
            <input type="text" class="mono" value=${vp}
                   oninput=${(e) => { setVp(e.target.value); setVpPreset('custom'); }} />
          </div>
        </div>
        <label class="vd-field">
          <span>${t('actions', null, 'Replay actions (optional)')}</span>
          <input type="text" class="grow mono" value=${actions}
                 placeholder='{"click":"#menu"} \u2014 optional deterministic replay steps'
                 spellcheck="false" autocomplete="off"
                 oninput=${(e) => setActions(e.target.value)} />
        </label>
        <div class="row gap">
          <button type="button" class="primary" disabled=${!!busy} onclick=${doCapture}>
            ${busy === 'capture' ? t('capturing', null, 'Capturing\u2026') : t('capture', null, 'Capture element')}
          </button>
          <button type="button" disabled=${!capture || !!busy} onclick=${doReplay}>
            ${busy === 'replay' ? t('replaying', null, 'Replaying\u2026') : t('replay', null, 'Replay (before/after)')}
          </button>
        </div>
        ${err ? html`<div class="vd-error" role="alert">${err}</div>` : null}
      </div>

      ${capture ? html`
        <div class="vd-section" id="vdCaptureResult">
          <h4>${t('element', null, 'Captured element')}</h4>
          <div class="vd-kv">
            <span>${t('selector', null, 'Element selector')}</span><code class="mono">${el.selector || selector || '\u2014'}</code>
            <span>${t('geometry', null, 'Viewport geometry')}</span><code class="mono">${geo ? jsonBlock(geo) : '\u2014'}</code>
            <span>${t('overflow', null, 'Overflow')}</span><code class="mono">${overflow ? jsonBlock(overflow) : '\u2014'}</code>
            ${box ? html`<span>${t('element', null, 'Element')}</span><code class="mono">${fmtBox(box)}</code>` : null}
          </div>
          ${shotSrc(shot) ? html`
            <div class="vd-shot-wrap">
              <span class="vd-label">${t('screenshot', null, 'Screenshot')}</span>
              <img class="vd-shot" alt=${t('screenshot', null, 'Screenshot')}
                   src=${shotSrc(shot)} />
            </div>` : null}
          ${styleKeys.length ? html`
            <div class="vd-styles">
              <span class="vd-label">${t('styles', null, 'Computed styles')}</span>
              <table class="vd-table">
                <tbody>${styleKeys.map((k) => html`
                  <tr key=${k}><td class="mono">${k}</td><td class="mono">${String(styles[k])}</td></tr>`)}
                </tbody>
              </table>
            </div>` : null}
          ${el.outer_html ? html`
            <div class="vd-outer">
              <span class="vd-label">${t('outer_html', null, 'Outer HTML (excerpt)')}</span>
              <pre class="vd-pre mono">${String(el.outer_html).slice(0, 4000)}</pre>
            </div>` : null}
          <div class="vd-cols">
            <div>
              <span class="vd-label">${t('console', null, 'Console errors')}</span>
              ${errList(capture.console_errors, t('no_errors', null, 'No errors.'))}
            </div>
            <div>
              <span class="vd-label">${t('network', null, 'Network errors')}</span>
              ${errList(capture.network_errors, t('no_errors', null, 'No errors.'))}
            </div>
          </div>
          <div class="vd-notice muted small-text">
            ${(capture && capture.redaction_notice) || t('redaction_notice', null, 'Sensitive values were redacted before storage, preview or export.')}
          </div>
        </div>` : null}

      ${capture ? html`
        <div class="vd-section" id="vdOutbound">
          <h4>${t('preview_title', null, 'Outbound material')}</h4>
          <p class="muted small-text">${t('preview_desc', null, 'Preview the redacted payload that would be dispatched to hosted infrastructure. Nothing leaves this machine until you preview, then explicitly consent below.')}</p>
          <div class="row gap">
            <button type="button" disabled=${!!busy} onclick=${doPreview}>
              ${busy === 'preview' ? t('previewing', null, 'Previewing\u2026') : t('preview_outbound', null, 'Preview outbound payload')}
            </button>
          </div>
          ${preview ? html`
            <pre class="vd-pre mono" id="vdPreviewPayload">${preview.payload ? jsonBlock(preview.payload) : jsonBlock(preview)}</pre>
            <div class="vd-kv">
              <span>payload_sha256</span><code class="mono">${preview.payload_sha256 || '\u2014'}</code>
              <span>bytes</span><code class="mono">${preview.bytes != null ? PDC.fmtInt(preview.bytes) : '\u2014'}</code>
              ${preview.expires_at ? html`<span>expires_at</span><code class="mono">${String(preview.expires_at)}</code>` : null}
            </div>
            <label class="vd-consent">
              <input type="checkbox" checked=${consent}
                     onchange=${(e) => onConsentChange(e.target.checked)} />
              <span>${t('consent', null, 'I explicitly consent to dispatching this redacted material')} \u2014 <span class="muted">${t('consent_hint', null, 'nothing is sent until this box is checked after a preview.')}</span></span>
            </label>
            <div class="row gap">
              <button type="button" class="primary" id="vdSendBtn" disabled=${!sendEnabled} onclick=${doSend}>
                ${busy === 'send' ? t('sending', null, 'Sending\u2026') : t('send', null, 'Send')}
              </button>
            </div>
            ${declined ? html`<div class="vd-notice muted small-text">${t('declined', null, 'Declined \u2014 nothing was sent.')}</div>` : null}
            ${sent ? html`<div class="vd-notice vd-ok small-text">${t('sent', null, 'Dispatched with consent.')}</div>` : null}`
          : html`<div class="tip">${t('preview_first', null, 'Run the outbound preview first.')}</div>`}
        </div>` : null}

      ${replay ? html`
        <div class="vd-section" id="vdReplayResult">
          <h4>${t('comparison', null, 'Before / after comparison')}</h4>
          <div class="vd-badge ${comp.overflow_resolved ? 'ok' : 'warn'}">
            ${comp.overflow_resolved
              ? t('overflow_resolved', null, 'Overflow resolved')
              : t('overflow_unresolved', null, 'Overflow unresolved')}
          </div>
          <div class="vd-cols">
            <div>
              <span class="vd-label">${t('before', null, 'Before')}</span>
              ${beforeImg ? html`<img class="vd-shot" alt=${t('before', null, 'Before')} src=${beforeImg} />`
                : html`<div class="tip">\u2014</div>`}
            </div>
            <div>
              <span class="vd-label">${t('after', null, 'After')}</span>
              ${afterImg ? html`<img class="vd-shot" alt=${t('after', null, 'After')} src=${afterImg} />`
                : html`<div class="tip">\u2014</div>`}
            </div>
          </div>
          <div class="vd-kv">
            <span>${t('geometry', null, 'Viewport geometry')}</span>
            <code class="mono">${jsonBlock(comp.geometry || replay.geometry || {})}</code>
            <span>${t('overflow', null, 'Overflow')}</span>
            <code class="mono">${jsonBlock(comp.overflow || {})}</code>
            <span>${t('console', null, 'Console errors')}</span>
            <code class="mono">${jsonBlock(comp.console || {})}</code>
            <span>${t('network', null, 'Network errors')}</span>
            <code class="mono">${jsonBlock(comp.network || {})}</code>
          </div>
        </div>` : null}
    </div>`;
}

// Opens the on-demand Visual Debugging modal (Command Palette / Tools menu).
// `initial` may prefill { url, selector, viewport }.
export function openVisualDebugModal(initial) {
  const mount = h('div', { class: 'vd-wrap' });
  PDC.modal(
    PDC.t('gui.visual.title', null, 'Visual Debugging'),
    mount,
    [{ label: PDC.t('gui.visual.close', null, 'Close') }],
    { wide: true, onClose: () => { render(null, mount); } }
  );
  render(html`<${VisualDebugView} initial=${initial || {}} />`, mount);
}

export { VisualDebugView, defaultUrl, shotSrc, viewportOrDefault };
