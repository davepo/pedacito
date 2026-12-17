import { PDC, callSettings, h, refreshState } from '../app.js';

export function downloadText(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
  h('a', { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const t = key => PDC.t('gui.tools.' + key);
const json = value => JSON.stringify(value, null, 2);
const pre = value => h('pre', { style: 'white-space:pre-wrap;overflow-wrap:anywhere', text: json(value) });

export function openDiagnostics() {
  const status = h('p', { role: 'status' });
  const output = h('div', {});
  const preview = h('div', {});
  const controls = h('fieldset', { style: 'border:0;min-width:0;padding:0' });
  async function run(request, show) {
    if (controls.disabled) return;
    const focus = document.activeElement;
    controls.disabled = true;
    status.textContent = PDC.t('common.loading');
    try {
      const result = await PDC.api('/api/models/diagnostics', request);
      if (!result.ok) { status.textContent = result.detail || PDC.t('errors.unknown'); return; }
      status.textContent = PDC.t('common.ok');
      show(result);
    } catch {
      status.textContent = PDC.t('errors.connection_failed');
    } finally {
      controls.disabled = false;
      if (document.activeElement === document.body && controls.isConnected) {
        (controls.contains(focus) ? focus : controls.querySelector('button')).focus();
      }
    }
  }
  function showReport({ report, doctor, scan }) {
    PDC.clear(output);
    output.append(h('button', { text: t('download'), onclick: () =>
      downloadText('diagnostics.json', json({ report, doctor, scan })) }));
    if (scan) output.append(pre(scan.servers));
    for (const f of doctor.findings) {
      const key = ['chat_templates', 'vram_fit', 'server_reachability'].includes(f.check) ? f.check : '';
      output.append(h('p', { class: 'note-box' }, h('b', { text: f.severity + ': ' + f.subject }),
        h('br'), key ? t(key) : f.message, h('br'), key ? f.message : f.action));
    }
    for (const p of report.profiles) {
      const fit = p.compatibility.headroom?.context_tokens_fit;
      const evidence = h('div', { role: 'status' });
      const card = h('section', { class: 'note-box' },
        h('b', { text: p.name + ' · ' + p.model }),
        h('p', { text: t('estimated') + ': ' + p.tier + ' · ' + t('context') + ': '
          + (fit?.value || '—') }),
        h('p', { text: t('measured') + ': ' + (p.fit ?? '—') + ' · '
          + (p.tok_per_s ?? '—') + ' tok/s · ' + p.status }),
        h('details', {}, h('summary', { text: t('compat') }), pre(p.compatibility)));
      if (p.trial) card.append(h('button', { text: t('trial'), onclick: async () => {
        if (!await PDC.confirm(t('trial') + ' — ' + p.name + '?', t('trial'))) return;
        run({ action: 'trial', profile: p.name, consent: true }, ({ trial }) => {
          evidence.textContent = `${trial.evidence.cases_passed}/${trial.evidence.cases_total} · ${trial.detail}`;
        });
      } }), evidence);
      output.append(card);
    }
    output.append(h('details', {}, h('summary', { text: t('roles') }),
      Object.entries(report.recommendations).map(([role, rec]) =>
        h('p', {}, h('b', { text: role + ': ' + (rec.name || '—') }), h('br'), rec.reason))));
    status.textContent = `${t('diagnostics')}: ${doctor.findings.length} · ${t('compat')}: ${report.profiles.length}`;
  }
  const file = h('input', { type: 'file', accept: '.json', onchange: async () => {
    PDC.clear(preview);
    const selected = file.files[0];
    if (!selected) return;
    let payload;
    try { payload = JSON.parse(await selected.text()); }
    catch { status.textContent = PDC.t('errors.invalid_value'); return; }
    run({ action: 'import', payload }, result => {
      preview.append(pre(result.preview));
      if (!result.preview.errors.length && Object.keys(result.preview.profiles).length) {
        preview.append(h('button', { text: t('addProfiles'), onclick: () =>
          run({ action: 'import', payload: result.preview, apply: true }, saved => {
            preview.replaceChildren(pre(saved.preview));
            refreshState();
          }) }));
      }
    });
  } });
  controls.append(h('div', { class: 'row', style: 'flex-wrap:wrap' },
    h('button', { text: PDC.t('gui.settings'), onclick: () => callSettings({ tab: 'profiles' }) }),
    h('button', { text: PDC.t('common.retry'), onclick: () => run({ action: 'report' }, showReport) }),
    h('button', { text: t('scan'), onclick: () => run({ action: 'scan' }, showReport) }),
    h('button', { text: t('exportProfiles'), onclick: () =>
      run({ action: 'export' }, r => downloadText('profiles.json', json(r.portable))) })),
  h('label', {}, t('importProfiles') + ' ', file), preview, output);
  PDC.modal(t('diagnostics'), h('div', {}, status, controls),
    [{ label: PDC.t('common.close') }], { wide: true });
  run({ action: 'report' }, showReport);
}
