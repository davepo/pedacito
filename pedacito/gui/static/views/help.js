// pedacito gui view -- ? Help drawer and the How pane (the reference answers that
// never touch the coding thread).

import { html, useEffect, useRef } from '../vendor.js';
import { $, HOW_TOPICS, PDC, S, askHow, clearHow, copyText, emit, helpClose, md, openSetting } from '../app.js';

// ---------------------------------------------------------------- how tab ----
function PathBadges(props) {
  const parts = String(props.text || '').split(/\s*→\s*/);
  return html`<span class="how-path">${parts.map((p, i) =>
    html`<span key=${i} class="how-step">${p}</span>`)}</span>`;
}

function CopyBlock(props) {
  return html`<div class=${'how-cmd' + (props.lang ? ' ' + props.lang : '')}>
    <pre><code>${props.text}</code></pre>
    <button class="ghost small" title="copy to the clipboard"
            onClick=${() => copyText(props.text)}>Copy</button>
  </div>`;
}

function HowFlags(props) {
  const flags = props.flags || [];
  const common = props.common || [];
  if (!flags.length && !common.length) return null;
  return html`<details class="how-flags">
    <summary>Flags (${flags.length}${common.length ? ' + ' + common.length + ' common' : ''})</summary>
    <ul>
      ${flags.map((f, i) => html`<li key=${'f' + i}><code>${f.flag}</code>: ${f.help}</li>`)}
      ${common.length ? html`<li class="muted"><b>Common project flags</b></li>` : null}
      ${common.map((f, i) => html`<li key=${'c' + i}><code>${f.flag}</code>: ${f.help}</li>`)}
    </ul>
  </details>`;
}

function HowAnswer(props) {
  const r = props.r || {};
  const M = r.matches || {};
  const gui = M.gui || [], cli = M.cli || [], settings = M.settings || [];
  return html`<div class="how-answer">
    <div class="how-meta">
      <span class=${'tag ' + (r.used_model ? 'act' : '')}>${r.used_model ? 'model synthesis' : 'deterministic reference'}</span>
      ${r.model_error ? html`<span class="muted small-text">model skipped: ${r.model_error}</span>` : null}
    </div>
    ${r.used_model && r.answer ? html`<div class="how-model md">${md(r.answer)}</div>` : null}
    ${gui.length ? html`<section class="how-sec">
      <h4>In the GUI</h4>
      ${gui.map((item, i) => html`<div key=${'g' + i} class="how-card">
        <div class="how-card-title">${item.title}</div>
        <div class="how-desc">${item.summary}</div>
        ${(item.steps || []).map((s, n) => html`<div key=${n} class="how-step-row">
          <${PathBadges} text=${s} /></div>`)}
      </div>`)}
    </section>` : null}
    ${cli.length ? html`<section class="how-sec">
      <h4>In the Terminal (CLI)</h4>
      ${cli.map((item, i) => html`<div key=${'c' + i} class="how-card">
        <div class="how-card-title"><code>pedacito ${item.name}</code></div>
        <div class="how-desc">${item.summary}</div>
        <div class="muted small-text"><code>${item.usage}</code></div>
        ${(item.examples || []).map((ex, n) => html`<${CopyBlock} key=${n} text=${ex} lang="sh" />`)}
        <${HowFlags} flags=${item.flags} common=${item.common ? (r.common_flags || []) : []} />
      </div>`)}
    </section>` : null}
    ${settings.length ? html`<section class="how-sec">
      <h4>Relevant Settings (<code>config.toml</code>)</h4>
      ${settings.map((item, i) => html`<div key=${'s' + i} class="how-card">
        <div class="how-card-title"><code>${item.key}</code>
          <span class="tag">${item.default_text}</span></div>
        <div class="how-desc">${item.help}</div>
        <div class="how-step-row"><${PathBadges} text=${item.gui} /></div>
        <div class="row how-actions">
          <button class="small" onClick=${() => openSetting(item.key)}>Open in Settings</button>
          ${item.profile_gui ? html`<span class="muted small-text">${item.profile_gui}</span>` : null}
        </div>
        <${CopyBlock} text=${item.toml} lang="toml" />
      </div>`)}
    </section>` : null}
    ${!gui.length && !cli.length && !settings.length ? html`
      <div class="tip">No reference item matched that question. Try one of the
      topic chips above, or ask about a command, a GUI panel, or a setting
      name.</div>` : null}
  </div>`;
}

function HowPane() {
  const hw = S.how;
  return html`<div id="howPane">
    <div class="how-hero">
      <div class="how-lede">Ask how to do anything in the CLI, where a feature
        lives in the GUI, or what a setting does. This drawer never touches your
        coding thread, and the reference answer works without a model.</div>
      <div class="how-chips">
        ${HOW_TOPICS.map((t, i) => html`<button key=${i} class="how-chip"
          onClick=${() => askHow(t[1])}>${t[0]}</button>`)}
      </div>
      <label class="chk how-model"><input type="checkbox" checked=${hw.useModel}
        onchange=${(e) => { S.how.useModel = e.target.checked; emit(); }} />
        Use model synthesis when a model server is reachable (falls back to the
        built-in reference automatically)</label>
    </div>
    ${hw.query ? html`<div class="how-question"><span class="tag">question</span>
      <b>${hw.query}</b></div>` : null}
    ${hw.loading ? html`<div class="tip">Searching the CLI, GUI navigation and
      settings reference…</div>` : null}
    ${hw.error ? html`<div class="note-box err">${hw.error}</div>` : null}
    ${hw.answer && !hw.loading ? html`<${HowAnswer} r=${hw.answer} />` : null}
  </div>`;
}

// The ? Help drawer: an ephemeral side panel above the composer. Esc closes
// it and focus returns to the ? Help button. It owns its own question input,
// so the composer draft is never read or written here.
function HelpDrawer() {
  const inRef = useRef(null);
  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape' && !e.defaultPrevented) { e.preventDefault(); helpClose(); }
    };
    document.addEventListener('keydown', onKey);
    if (inRef.current) inRef.current.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      const active = document.activeElement;
      if (!active || active === document.body || (active.closest && active.closest('#helpDrawer'))) {
        const btn = $('helpBtn');
        if (btn) btn.focus();
      }
    };
  }, []);
  const label = PDC.t('gui.help.close', null, 'Close help (Esc)');
  return html`<section id="helpDrawer" class="help-drawer" role="dialog" aria-modal="false"
      aria-labelledby="helpTitle">
    <div class="help-head">
      <b id="helpTitle">? ${PDC.t('gui.help.title', null, 'Help')}</b>
      <span class="muted small-text grow">${PDC.t('gui.help.subtitle', null, 'Answers stay out of this chat thread.')}</span>
      <button class="ghost small" onClick=${clearHow}>${PDC.t('gui.clear', null, 'Clear')}</button>
      <button class="small" title=${label} aria-label=${label} onClick=${helpClose}>\u00d7</button>
    </div>
    <div class="help-ask">
      <input ref=${inRef} id="helpInput" type="text" spellcheck="false" autocomplete="off"
             aria-label=${PDC.t('gui.help.input_label', null, 'Ask about pedacito')}
             placeholder=${PDC.t('gui.help.placeholder', null, 'e.g. how do I disable thinking?')}
             defaultValue=${S.how.draft || ''}
             oninput=${(e) => { S.how.draft = e.target.value; }}
             onkeydown=${(e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); askHow(S.how.draft); } }} />
      <button class="small primary" onClick=${() => askHow(S.how.draft)}>${PDC.t('gui.help.ask', null, 'Ask')}</button>
    </div>
    <div class="help-body"><${HowPane} /></div>
  </section>`;
}

export { HelpDrawer, HowPane };
