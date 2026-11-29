// pedacito gui view -- review artifacts sub-tab (self-contained SVG/HTML panels).
// Each artifact is framed with sandbox="allow-scripts" and never
// allow-same-origin: the server answers /api/artifacts/<id>/view with the
// opaque-origin preview CSP, so a panel cannot reach the GUI origin.

import { html, useEffect, useState } from '../vendor.js';
import { PDC } from '../app.js';

function ArtifactsPane() {
  const [items, setItems] = useState(null);
  const [selected, setSelected] = useState('');
  const [error, setError] = useState('');
  const load = () => {
    PDC.api('/api/artifacts').then((j) => {
      if (!j.ok) {
        setError(j.detail || PDC.t('gui.artifacts.load_failed', null, 'Could not load artifacts.'));
        setItems([]);
        return;
      }
      setError('');
      setItems(j.artifacts || []);
    });
  };
  useEffect(() => { load(); }, []);
  if (items === null) {
    return html`<div class="artifacts-pane"><div class="tip">${PDC.t('gui.artifacts.loading', null, 'Loading artifacts\u2026')}</div></div>`;
  }
  const current = items.find((a) => a.artifact_id === selected) || items[0] || null;
  return html`
    <div class="artifacts-pane">
      <div class="artifacts-bar">
        <b>${PDC.t('gui.artifacts.title', null, 'Review artifacts')}</b>
        <button class="small" title=${PDC.t('gui.artifacts.refresh', null, 'reload the artifact list')}
                onClick=${load}>\u21BB</button>
      </div>
      ${error ? html`<div class="note-box err">${error}</div>` : null}
      ${!items.length ? html`<div class="tip">${PDC.t('gui.artifacts.none', null, 'No artifacts yet. Build a diff heatmap or coverage visual, or export with --include-artifacts.')}</div>` : html`
        <div class="artifacts-list">
          ${items.map((a) => html`
            <button key=${a.artifact_id} class=${'small artifact-item' + (current && current.artifact_id === a.artifact_id ? ' on' : '')}
                    title=${a.artifact_id} onClick=${() => setSelected(a.artifact_id)}>
              <span class="tag">${a.kind}</span> ${a.title || a.artifact_id}
            </button>`)}
        </div>
        ${current ? html`<iframe class="artifact-frame" sandbox="allow-scripts"
                                 title=${current.title || current.artifact_id}
                                 src=${'/api/artifacts/' + encodeURIComponent(current.artifact_id) + '/view'}></iframe>` : null}`}
    </div>`;
}

export { ArtifactsPane };
