// pedacito gui view -- Model Benchmark Runner dialog.

import { html, render } from '../vendor.js';
import { PDC, S, clear, copyText, emit, h, job, md, openProject } from '../app.js';
import { downloadText } from './diagnostics.js';

// ---------------------------------------------------------------- benchmarks ---
// Model Benchmark Runner: pick a configured profile and one of the six
// built-in diagnostic projects. The server runs generation + both verification
// passes as a background job; this dialog polls /api/benchmarks and then shows
// the scorecard, the report, and a one-click switch into the generated folder.
//
// WP-9803 adds a second tab, "Intelligence · Speed · Cost": the curated offline
// task suite runs through the real tool loop and reports an Ability / Speed /
// Cost scorecard side by side. Hosted profiles are gated behind an explicit
// consent checkbox plus a finite max-cost cap; without both the backend refuses
// with zero API calls.
function openBenchmarks() {
  const st = { catalog: [], profiles: [], profileModels: {}, recent: [],
               bench: '', profile: '', base: '', jobId: 0, timer: 0,
               running: false, last: null,
               intTab: false, intLoaded: false, intJobId: 0, intTimer: 0,
               intPolls: 0, intRunning: false, intLast: null, intPrev: '',
               intHosted: new Set(), intTasks: [] };
  const benchSel = h('select', { id: 'benchSelect' });
  const profSel = h('select', { id: 'benchProfile' });
  const baseIn = h('input', { type: 'text', class: 'mono grow', spellcheck: false,
    placeholder: 'optional output parent (defaults to a benchmarks/ folder)' });
  const desc = h('div', { class: 'bench-desc' });
  const statusLine = h('div', { class: 'bench-status' });
  const resultBox = h('div', { class: 'bench-result' });
  const recentBox = h('div', { class: 'bench-recent' });
  const runBtn = h('button', { class: 'primary', text: 'Run Benchmark' });
  const browseBtn = h('button', { text: 'Browse\u2026', onclick: () => {
    PDC.browse({ title: 'Choose an output parent folder', start: baseIn.value || st.base || '',
      pickLabel: 'Use this folder', onPick: (p) => { baseIn.value = p; } });
  } });

  const ti = (key, vars, fb) => PDC.t('gui.benchint.' + key, vars, fb);
  const na = '\u2014';
  const num = (v) => (typeof v === 'number' && isFinite(v)) ? v : null;
  const fmt = (n) => PDC.fmtInt(n);
  const sec = (v) => {
    const n = num(v);
    if (n == null) return na;
    return n >= 120 ? (n / 60).toFixed(1) + ' min' : (n < 10 ? n.toFixed(2) : n.toFixed(1)) + ' s';
  };
  const usd = (v) => { const n = num(v); return n == null ? na : '$' + n.toFixed(2); };
  const pct = (v) => {
    const n = num(v);
    if (n == null) return na;
    return (n <= 1 ? n * 100 : n).toFixed(1) + '%';
  };
  const txt = (v, fb) => {
    const s = String(v == null ? '' : v).trim();
    return s || (fb || na);
  };
  const perHour = (v) => { const n = num(v); return n == null ? na : n.toFixed(1); };
  const vramMb = (co, prefix) => {
    const p = prefix || 'peak_vram';
    const mb = num(co[p + '_mb']);
    if (mb != null) return mb;
    const gb = num(co[p + '_gb']);
    return gb != null ? gb * 1024 : null;
  };

  const currentBench = () => st.catalog.find((b) => b.id === benchSel.value) || st.catalog[0];
  const refreshDesc = () => {
    const b = currentBench();
    clear(desc);
    if (!b) return;
    desc.appendChild(h('div', { class: 'bench-title' }, h('b', { text: b.title }),
      h('span', { class: 'tag', text: b.category })));
    desc.appendChild(h('div', { class: 'muted small-text', text: b.description }));
    desc.appendChild(h('div', { class: 'bench-tests', text: 'Exposes: ' + b.what_it_tests }));
    desc.appendChild(h('div', { class: 'muted small-text',
      text: b.checks + ' hidden rubric checks \u00b7 deliverables: ' + (b.deliverables || []).join(', ') }));
  };
  const scorecard = (run) => {
    clear(resultBox);
    if (!run) return;
    const rub = run.rubric || { passed: 0, total: 0 };
    const mt = run.model_tests || { passed: 0, total: 0, ran: false, ok: false };
    const ok = rub.passed === rub.total && mt.ok;
    const warn = !ok && (rub.passed > 0 || mt.passed > 0);
    const box = h('div', { class: 'bench-score ' + (ok ? 'ok' : warn ? 'warn' : 'bad') });
    box.appendChild(h('div', { class: 'bench-score-head' },
      h('span', { class: 'bench-big', text: rub.passed + '/' + rub.total }),
      h('span', { class: 'muted', text: ' holdout rubric checks passed' }),
      h('span', { class: 'tag ' + (ok ? 'ok' : warn ? 'act' : ''), text: ok ? 'PASS' : warn ? 'PARTIAL' : 'FAIL' })));
    const grid = h('div', { class: 'bench-grid' });
    const metric = (label, value) => {
      grid.appendChild(h('div', { class: 'bench-metric' },
        h('span', { class: 'muted small-text', text: label }),
        h('b', { text: value })));
    };
    metric('Model tests', mt.ran ? (mt.passed + '/' + mt.total + (mt.ok ? ' passed' : ' failed')) : 'none generated');
    metric('Duration', Number(run.duration || 0).toFixed(1) + 's');
    metric('Tokens', fmt((run.stats || {}).total_tokens || 0));
    metric('Calls', fmt((run.stats || {}).calls || 0));
    metric('Repairs', fmt(run.repair_rounds || 0));
    metric('Profile', run.profile || 'default');
    box.appendChild(grid);
    if (run.svg_preview) {
      box.appendChild(h('figure', { class: 'bench-svg' },
        h('img', { src: run.svg_preview, alt: 'SVG drawing produced by the model' }),
        h('figcaption', { class: 'muted small-text', text: 'Rendered from the generated SVG (sandboxed image, scripts disabled).' })));
    }
    const shortcomings = run.shortcomings || [];
    if (shortcomings.length) {
      const list = h('ul', { class: 'bench-short' });
      shortcomings.slice(0, 10).forEach((s) => list.appendChild(h('li', { text: s })));
      box.appendChild(h('div', { class: 'bench-label', text: 'Shortcomings detected' }));
      box.appendChild(list);
    } else {
      box.appendChild(h('div', { class: 'tip', text: 'No shortcomings: every model test and holdout check passed.' }));
    }
    const actions = h('div', { class: 'row gap bench-actions' },
      h('button', { class: 'primary', text: 'Open Generated Project', onclick: () => {
        m.close();
        openProject(run.project_dir, run.profile || '');
      } }),
      h('button', { text: 'Copy project path', onclick: () => copyText(run.project_dir) }));
    box.appendChild(actions);
    box.appendChild(h('div', { class: 'muted small-text mono bench-path', text: run.project_dir || '' }));
    if (run.report) {
      const details = h('details', { class: 'bench-report' },
        h('summary', { text: 'BENCHMARK_REPORT.md' }),
        h('div', { class: 'md' }));
      render(html`<div class="md">${md(run.report)}</div>`, details.lastChild);
      box.appendChild(details);
    }
    resultBox.appendChild(box);
  };
  const showRecent = (runs) => {
    clear(recentBox);
    if (!runs || !runs.length) return;
    recentBox.appendChild(h('div', { class: 'bench-label', text: 'Recent runs' }));
    runs.slice(0, 8).forEach((r) => {
      const row = h('div', { class: 'bench-recent-row' },
        h('span', { class: 'tag', text: (r.rubric || {}).passed + '/' + (r.rubric || {}).total }),
        h('span', { class: 'bench-recent-title', text: (r.title || r.benchmark_id || '') + ' \u00b7 ' + (r.profile || 'default') }),
        h('span', { class: 'muted small-text', text: (r.started_at || '').replace('T', ' ').slice(0, 19) }));
      row.addEventListener('click', () => { st.last = r; scorecard(r); });
      recentBox.appendChild(row);
    });
  };
  const finish = (run) => {
    st.running = false;
    st.jobId = 0;
    runBtn.disabled = false;
    runBtn.textContent = 'Run Benchmark';
    st.last = run;
    statusLine.textContent = 'Finished.';
    scorecard(run);
    PDC.api('/api/benchmarks').then((j) => { if (j.ok) showRecent(j.recent || []); });
  };
  const poll = () => {
    clearTimeout(st.timer);
    PDC.api('/api/benchmarks').then((j) => {
      if (!j.ok) { statusLine.textContent = j.detail || 'Could not read benchmark status.'; return; }
      if (j.last_run && st.jobId && j.last_run.job_id === st.jobId) { finish(j.last_run); return; }
      if (!st.jobId) return;
      if (!j.job || j.job.id !== st.jobId) {
        st.running = false;
        runBtn.disabled = false;
        runBtn.textContent = 'Run Benchmark';
        statusLine.textContent = 'The benchmark job ended without a report; see Activity/Chat for the error.';
        return;
      }
      statusLine.textContent = 'Running\u2026 generation and verification can take a few minutes. Watch Activity/Chat for live progress.';
      st.timer = setTimeout(poll, 1500);
    }).catch(() => { st.timer = setTimeout(poll, 2500); });
  };
  const run = () => {
    const b = currentBench();
    if (!b) { PDC.toast('No benchmark selected.', true); return; }
    if (st.running) return;
    st.running = true;
    st.last = null;
    runBtn.disabled = true;
    runBtn.textContent = 'Running\u2026';
    clear(resultBox);
    statusLine.textContent = 'Starting\u2026';
    PDC.api('/api/benchmarks/run', {
      profile: profSel.value, benchmark_id: b.id, base_dir: baseIn.value.trim(),
    }).then((j) => {
      if (!j.ok) {
        st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Benchmark';
        statusLine.textContent = j.detail || 'Could not start the benchmark.';
        PDC.toast(j.detail || 'benchmark did not start', true);
        return;
      }
      st.jobId = j.job;
      statusLine.textContent = 'Running\u2026 watch Activity/Chat for live progress.';
      poll();
    }).catch((e) => {
      st.running = false; runBtn.disabled = false; runBtn.textContent = 'Run Benchmark';
      statusLine.textContent = 'Could not start the benchmark: ' + e;
    });
  };
  benchSel.addEventListener('change', () => { refreshDesc(); emit(); });
  runBtn.addEventListener('click', run);

  // ------------------------------------------------- intelligence tab (WP-9803)
  const intProfSel = h('select', { id: 'benchIntProfile' });
  const intMaxCost = h('input', { type: 'number', id: 'benchIntMaxCost', min: 0.01,
    step: 0.01, class: 'bi-cost' });
  const intConsent = h('input', { type: 'checkbox', id: 'benchIntConsent' });
  const intTaskBox = h('div', { class: 'bi-tasks', role: 'group' });
  const intStatus = h('div', { class: 'bench-status', role: 'status' });
  const intRefusal = h('div', { class: 'bench-status bi-refusal', role: 'alert' });
  const intRefusalText = h('span', { text: '' });
  intRefusal.appendChild(intRefusalText);
  intRefusal.hidden = true;
  const intResult = h('div', { class: 'bench-result' });
  const intRunBtn = h('button', { class: 'primary', text: ti('run') });

  const isHostedProfile = (name) => {
    const wanted = String(name || '').trim();
    if (wanted) return st.intHosted.has(wanted);
    return st.intHosted.has(String(S.status.default_profile || ''));
  };
  const capValue = () => {
    const n = Number(intMaxCost.value);
    return (isFinite(n) && n > 0) ? n : null;
  };
  const refreshIntGate = () => {
    if (st.intRunning) { intRunBtn.disabled = true; return; }
    const hosted = isHostedProfile(intProfSel.value);
    const cap = capValue();
    const allowed = !hosted || (intConsent.checked && cap != null);
    intRunBtn.disabled = !allowed;
    intRefusal.hidden = allowed;
    if (!allowed) intRefusalText.textContent = ti('guard');
  };
  const selectedTaskIds = () =>
    st.intTasks.filter((t) => t.el.checked).map((t) => t.id);

  const biCard = (title, rows) => {
    const card = h('div', { class: 'bi-card' },
      h('div', { class: 'bi-card-title', text: title }));
    rows.forEach(([label, value]) => {
      if (value == null) return;
      card.appendChild(h('div', { class: 'bi-row' },
        h('span', { class: 'muted small-text', text: label }),
        h('b', { text: value })));
    });
    return card;
  };
  const checkMark = (passed) =>
    passed === true ? '\u2713' : passed === false ? '\u2717' : '\u00b7';
  const checkLabel = (c) => {
    if (typeof c === 'string') return c;
    if (c && typeof c === 'object') {
      return txt(c.name || c.id || c.title || c.description || c.check, '');
    }
    return '';
  };
  const intScorecard = (run) => {
    clear(intResult);
    if (!run || typeof run !== 'object') {
      intResult.appendChild(h('div', { class: 'muted small-text', text: ti('no_run') }));
      return;
    }
    const ab = run.ability || {};
    const sp = run.speed || run.timing || {};
    const co = run.cost || {};
    const box = h('div', { class: 'bench-score' });
    const head = h('div', { class: 'bench-score-head' },
      h('b', { text: txt(run.profile, 'default') }),
      run.model ? h('span', { class: 'muted', text: txt(run.model) }) : null,
      run.offline || run.endpoint_kind === 'local'
        ? h('span', { class: 'tag ok', text: ti('offline') }) : null,
      h('span', { class: 'muted small-text',
        text: txt(run.started_at, '').replace('T', ' ').slice(0, 19) }));
    box.appendChild(head);

    const cards = h('div', { class: 'bi-cards' });
    const totalN = num(ab.total);
    cards.appendChild(biCard(ti('ability'), [
      [ti('first_pass'), totalN != null && num(ab.first_pass_solved) != null
        ? fmt(ab.first_pass_solved) + ' / ' + fmt(totalN) : null],
      [ti('first_pass_rate'), pct(ab.first_pass_rate)],
      [ti('final'), totalN != null && num(ab.final_solved) != null
        ? fmt(ab.final_solved) + ' / ' + fmt(totalN) : null],
      [ti('final_rate'), pct(ab.final_rate)],
    ]));
    cards.appendChild(biCard(ti('speed'), [
      [ti('solves_per_hour'), perHour(sp.solves_per_hour)],
      [ti('median_solve'), sec(sp.median_solve_s)],
      [ti('cold_load'), sec(sp.cold_load_s)],
      [ti('warm_solve'), sec(sp.warm_solve_s)],
      [ti('ttft'), sec(sp.ttft_s)],
      [ti('tok_per_s'), num(sp.sustained_tok_per_s) != null
        ? sp.sustained_tok_per_s.toFixed(1) : null],
      [ti('turns'), num(sp.turns_to_solution) != null
        ? fmt(sp.turns_to_solution) : null],
    ]));
    cards.appendChild(biCard(ti('cost'), [
      [ti('per_task'), usd(co.usd_per_verified_task)],
      [ti('total_cost'), usd(co.total_usd)],
      [ti('peak_vram'), vramMb(co) != null ? fmt(vramMb(co)) + ' MB' : null],
      [ti('peak_ram'), vramMb(co, 'peak_ram') != null
        ? fmt(vramMb(co, 'peak_ram')) + ' MB' : null],
      (co.local_api_cost_usd != null || run.offline)
        ? [ti('local_free'), usd(co.local_api_cost_usd != null ? co.local_api_cost_usd : 0)]
        : null,
    ].filter(Boolean)));
    box.appendChild(cards);

    const hw = run.hardware || run.fingerprint || {};
    const hwText = Object.keys(hw)
      .filter((k) => hw[k] != null && typeof hw[k] !== 'object')
      .map((k) => k + ': ' + String(hw[k]))
      .join(' \u00b7 ');
    if (hwText) {
      box.appendChild(h('div', { class: 'muted small-text mono bi-fingerprint',
        text: ti('fingerprint') + ' \u2014 ' + hwText }));
    }

    const tasks = (Array.isArray(run.task_results) && run.task_results.length)
      ? run.task_results
      : (Array.isArray(run.tasks) ? run.tasks : []);
    if (tasks.length) {
      box.appendChild(h('div', { class: 'bench-label', text: ti('breakdown') }));
      const list = h('div', { class: 'bi-tasklist' });
      tasks.forEach((tk) => {
        const finalOk = tk.final_ok !== undefined ? tk.final_ok : tk.final_solved;
        const firstOk = tk.first_pass_ok !== undefined ? tk.first_pass_ok : tk.first_pass_solved;
        const okFinal = finalOk === true;
        const row = h('div', { class: 'bi-task ' + (okFinal ? 'ok' : 'bad') },
          h('span', { class: 'bi-mark', title: ti('first_pass'), text: checkMark(firstOk) }),
          h('span', { class: 'bi-mark', text: checkMark(finalOk) }),
          h('span', { class: 'bi-task-title', text: txt(tk.title || tk.id) }),
          h('span', { class: 'muted small-text bi-task-metrics',
            text: [ti('cold_load') + ' ' + sec(tk.cold_load_s),
                   ti('warm_solve') + ' ' + sec(tk.warm_solve_s),
                   ti('ttft') + ' ' + sec(tk.ttft_s),
                   ti('turns') + ' ' + txt(tk.turns),
                   usd(tk.cost_usd)].join(' \u00b7 ') }));
        const checks = Array.isArray(tk.checks) ? tk.checks
          : (tk.grader && Array.isArray(tk.grader.checks) ? tk.grader.checks : []);
        if (checks.length) {
          const cl = h('div', { class: 'bi-checks' });
          checks.forEach((c) => {
            const passed = (c && typeof c === 'object')
              ? (c.passed === undefined ? c.ok : c.passed) : undefined;
            cl.appendChild(h('span', { class: 'bi-check' },
              h('span', { class: 'bi-mark', text: checkMark(passed) }),
              h('span', { text: checkLabel(c) })));
          });
          row.appendChild(cl);
        }
        list.appendChild(row);
      });
      box.appendChild(list);
    }

    box.appendChild(h('div', { class: 'row gap bench-actions' },
      h('button', { text: ti('export_json'), onclick: () => exportInt('json') }),
      h('button', { text: ti('export_md'), onclick: () => exportInt('md') })));
    intResult.appendChild(box);
  };
  const exportInt = (format) => {
    intStatus.textContent = PDC.t('common.loading');
    PDC.api('/api/benchmarks/intelligence/export', { format }).then((j) => {
      if (j && j.ok && typeof j.content === 'string') {
        downloadText(j.filename || ('intelligence-benchmark.' + (j.format || format)), j.content);
        intStatus.textContent = '';
      } else {
        intStatus.textContent = ti('export_fail') + (j && j.detail ? ' \u2014 ' + j.detail : '');
        PDC.toast(ti('export_fail'), true);
      }
    }).catch(() => { intStatus.textContent = ti('export_fail'); PDC.toast(ti('export_fail'), true); });
  };
  const endInt = (run, message) => {
    st.intRunning = false;
    st.intJobId = 0;
    st.intPolls = 0;
    clearTimeout(st.intTimer);
    intRunBtn.disabled = false;
    intRunBtn.textContent = ti('run');
    refreshIntGate();
    if (run) { st.intLast = run; intScorecard(run); }
    intStatus.textContent = message || '';
  };
  const pollInt = () => {
    clearTimeout(st.intTimer);
    st.intPolls += 1;
    if (st.intPolls > 900) { endInt(null, ti('job_lost')); return; }
    PDC.api('/api/benchmarks/intelligence').then((j) => {
      if (!j.ok) { st.intTimer = setTimeout(pollInt, 3000); return; }
      const run = j.last_run || null;
      const jobInfo = j.job
        ? (typeof j.job === 'object' ? j.job : { id: j.job })
        : null;
      const stillActive = jobInfo
        ? (jobInfo.active === true || jobInfo.running === true
          || (jobInfo.id != null && jobInfo.id === st.intJobId
              && jobInfo.active === undefined))
        : false;
      if (run) {
        const newer = (run.started_at || '') !== st.intPrev
          || (st.intJobId && run.job_id === st.intJobId);
        if (newer && (!st.intJobId || run.job_id == null || run.job_id === st.intJobId)) {
          endInt(run);
          return;
        }
      }
      if (jobInfo && st.intJobId && jobInfo.id !== st.intJobId && !stillActive) {
        const kind = String(jobInfo.kind || '');
        if (!kind || kind.indexOf('intellig') >= 0) {
          endInt(null, ti('job_lost'));
          return;
        }
      }
      intStatus.textContent = ti('running');
      st.intTimer = setTimeout(pollInt, 2000);
    }).catch(() => { st.intTimer = setTimeout(pollInt, 3000); });
  };
  const runInt = () => {
    if (st.intRunning) return;
    const ids = selectedTaskIds();
    if (!ids.length) { intStatus.textContent = ti('pick_task_hint'); return; }
    const hosted = isHostedProfile(intProfSel.value);
    const cap = capValue();
    if (hosted && !(intConsent.checked && cap != null)) {
      refreshIntGate();
      return;
    }
    st.intRunning = true;
    intRunBtn.disabled = true;
    intRunBtn.textContent = ti('running');
    intRefusal.hidden = true;
    clear(intResult);
    intStatus.textContent = PDC.t('common.loading');
    PDC.api('/api/benchmarks/intelligence/run', {
      profile: intProfSel.value, tasks: ids,
      allow_hosted: intConsent.checked, max_cost: cap,
    }).then((j) => {
      if (!j || !j.ok) {
        st.intRunning = false;
        intRunBtn.disabled = false;
        intRunBtn.textContent = ti('run');
        refreshIntGate();
        intRefusal.hidden = false;
        intRefusalText.textContent =
          (j && j.refused ? ti('refused') + ': ' : '') + txt(j && j.detail, PDC.t('errors.unknown'));
        PDC.toast(intRefusalText.textContent, true);
        return;
      }
      st.intJobId = (j.job != null && typeof j.job !== 'object') ? j.job : 0;
      st.intPolls = 0;
      intStatus.textContent = ti('running');
      pollInt();
    }).catch((e) => {
      st.intRunning = false;
      intRunBtn.disabled = false;
      intRunBtn.textContent = ti('run');
      refreshIntGate();
      intStatus.textContent = PDC.t('errors.connection_failed') + (e ? ' (' + e + ')' : '');
    });
  };
  intRunBtn.addEventListener('click', runInt);
  intConsent.addEventListener('change', refreshIntGate);
  intMaxCost.addEventListener('input', refreshIntGate);
  intProfSel.addEventListener('change', refreshIntGate);

  const fillIntTasks = (tasks) => {
    clear(intTaskBox);
    st.intTasks = [];
    (tasks || []).forEach((tk) => {
      const id = txt(tk && tk.id, '');
      if (!id) return;
      const el = h('input', { type: 'checkbox', checked: true });
      const row = h('label', { class: 'bi-task-pick' }, el,
        h('span', { class: 'bi-task-pick-title', text: txt(tk.title, id) }),
        h('span', { class: 'muted small-text', text: txt(tk.category, '') }));
      intTaskBox.appendChild(row);
      st.intTasks.push({ id, el });
    });
  };
  const setAllTasks = (on) => {
    st.intTasks.forEach((t) => { t.el.checked = on; });
  };
  const loadIntelligence = () => {
    clear(intTaskBox);
    clear(intResult);
    intTaskBox.appendChild(h('div', { class: 'muted small-text', text: PDC.t('common.loading') }));
    intResult.appendChild(h('div', { class: 'muted small-text', text: PDC.t('common.loading') }));
    PDC.api('/api/benchmarks/intelligence').then((j) => {
      if (!j || !j.ok) {
        clear(intTaskBox);
        clear(intResult);
        intStatus.textContent = txt(j && j.detail, PDC.t('errors.connection_failed'));
        return;
      }
      clear(intTaskBox);
      clear(intResult);
      st.intTasks = [];
      fillIntTasks(j.tasks || []);
      const hosted = Array.isArray(j.hosted_profiles) ? j.hosted_profiles : null;
      if (hosted) st.intHosted = new Set(hosted.map((p) => String(p)));
      else {
        const org = PDC.organizeProfiles
          ? PDC.organizeProfiles(S.status, j.profiles || st.profiles)
          : { groups: { local: [], hosted: [] } };
        st.intHosted = new Set(org.groups.hosted || []);
      }
      const defCost = num(j.default_max_cost) != null ? num(j.default_max_cost)
        : num(j.guard && j.guard.default_max_cost);
      intMaxCost.value = defCost != null && defCost > 0 ? String(defCost) : '1.00';
      clear(intProfSel);
      const names = (j.profiles || st.profiles || []).map((p) => String(p));
      intProfSel.appendChild(h('option', { value: '',
        text: '(default' + (S.status.default_profile ? ': ' + S.status.default_profile : '') + ')' }));
      const localNames = names.filter((p) => !st.intHosted.has(p));
      const hostedNames = names.filter((p) => st.intHosted.has(p));
      const addOptGroup = (label, list, isHosted) => {
        if (!list.length) return;
        const og = h('optgroup', { label });
        list.forEach((p) => {
          og.appendChild(h('option', { value: p,
            text: p + (st.profileModels[p] ? ' \u00b7 ' + st.profileModels[p] : '')
              + (isHosted ? ' [hosted]' : '') }));
        });
        intProfSel.appendChild(og);
      };
      addOptGroup(PDC.t('settings.profiles.group.local', null, 'Local'), localNames, false);
      addOptGroup(PDC.t('settings.profiles.group.hosted', null, 'Hosted'), hostedNames, true);
      const active = String(S.status.profile || '');
      if (active && names.includes(active)) intProfSel.value = active;
      else if (localNames.length) intProfSel.value = localNames[0];
      st.intLast = j.last_run || null;
      st.intPrev = st.intLast ? String(st.intLast.started_at || '') : '';
      const guardExtra = j.guard && typeof j.guard === 'object'
        ? txt(j.guard.message || j.guard.detail || j.guard.note, '') : '';
      if (guardExtra) {
        intResult.appendChild(h('div', { class: 'tip bi-guard-extra', text: guardExtra }));
      }
      intScorecard(st.intLast);
      refreshIntGate();
    }).catch(() => {
      clear(intTaskBox);
      clear(intResult);
      intStatus.textContent = PDC.t('errors.connection_failed');
    });
  };

  // ------------------------------------------------------------- tabs + body ---
  const diagPane = h('div', { class: 'bench-wrap' },
    h('div', { class: 'bench-intro' },
      h('h4', { text: 'Test a profile against a diagnostic mini-project' }),
      h('div', { class: 'muted small-text', text: 'Pedacito generates the project with the selected profile, runs the model\u2019s own tests, then runs a hidden deterministic rubric. The generated folder is kept on disk.' })),
    h('div', { class: 'bench-form' },
      h('label', { class: 'bench-field' }, h('span', { text: 'Profile / model' }), profSel),
      h('label', { class: 'bench-field' }, h('span', { text: 'Benchmark task' }), benchSel)),
    desc,
    h('label', { class: 'bench-field' }, h('span', { text: 'Output parent directory' }),
      h('div', { class: 'row gap' }, baseIn, browseBtn)),
    h('div', { class: 'row gap bench-runrow' }, runBtn, statusLine),
    resultBox, recentBox);

  const intPane = h('div', { class: 'bench-wrap', hidden: true },
    h('div', { class: 'bench-intro' },
      h('h4', { text: ti('tab') }),
      h('div', { class: 'muted small-text', text: ti('intro') }),
      h('div', { class: 'tip', text: ti('guard') })),
    h('div', { class: 'bench-form bi-form' },
      h('label', { class: 'bench-field' }, h('span', { text: ti('profile') }), intProfSel),
      h('label', { class: 'bench-field' }, h('span', { text: ti('max_cost') }), intMaxCost)),
    h('label', { class: 'bi-consent' }, intConsent, h('span', { text: ti('hosted_consent') })),
    h('div', { class: 'bi-taskhead' },
      h('div', { class: 'bench-label', text: ti('tasks') }),
      h('div', { class: 'row gap' },
        h('button', { text: ti('select_all'), onclick: () => setAllTasks(true) }),
        h('button', { text: ti('clear'), onclick: () => setAllTasks(false) }))),
    intTaskBox,
    h('div', { class: 'row gap bench-runrow' }, intRunBtn, intStatus),
    intRefusal,
    intResult);

  if (!document.getElementById('pdc-benchint-style')) {
    const style = h('style', { id: 'pdc-benchint-style', text: [
      '.bi-cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }',
      '.bi-card { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;',
      '  background: var(--surface-alt); display: flex; flex-direction: column; gap: 4px; min-width: 0; }',
      '.bi-card-title { font-weight: 700; font-size: 12px; color: var(--accent); }',
      '.bi-row { display: flex; justify-content: space-between; gap: 8px; align-items: baseline; }',
      '.bi-row b { text-align: right; font-size: 12px; overflow-wrap: anywhere; }',
      '.bi-tasks { display: flex; flex-direction: column; gap: 3px; max-height: 190px; overflow: auto;',
      '  border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; }',
      '.bi-task-pick { display: flex; gap: 8px; align-items: baseline; font-size: 12px; }',
      '.bi-task-pick-title { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }',
      '.bi-consent { display: flex; gap: 8px; align-items: baseline; font-size: 12px; }',
      '.bi-cost { width: 120px; }',
      '.bi-refusal { color: var(--danger); }',
      '.bi-fingerprint { word-break: break-word; margin-top: 6px; }',
      '.bi-tasklist { display: flex; flex-direction: column; gap: 4px; margin-top: 4px; }',
      '.bi-task { display: flex; gap: 8px; align-items: baseline; padding: 5px 7px; flex-wrap: wrap;',
      '  border: 1px solid var(--border); border-radius: 7px; font-size: 12px; }',
      '.bi-task.ok { border-left: 3px solid var(--success); }',
      '.bi-task.bad { border-left: 3px solid var(--danger); }',
      '.bi-task-title { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; font-weight: 600; }',
      '.bi-task-metrics { flex-basis: 100%; word-break: break-word; }',
      '.bi-mark { font-weight: 800; }',
      '.bi-checks { flex-basis: 100%; display: flex; flex-wrap: wrap; gap: 4px 12px; padding-left: 2px; }',
      '.bi-check { display: inline-flex; gap: 4px; font-size: 11.5px; color: var(--muted); }',
      '@media (max-width: 760px) { .bi-cards { grid-template-columns: 1fr; } }',
    ].join('\n') });
    document.head.appendChild(style);
  }

  const tabs = h('div', { class: 'stabs' });
  const tabBtns = {};
  [['diag', ti('tab_diag')], ['int', ti('tab')]].forEach(([key, label]) => {
    const btn = h('button', {
      class: key === 'diag' ? 'on' : '', text: label,
      onclick: () => {
        st.intTab = key === 'int';
        tabBtns.diag.className = st.intTab ? '' : 'on';
        tabBtns.int.className = st.intTab ? 'on' : '';
        diagPane.hidden = st.intTab;
        intPane.hidden = !st.intTab;
        if (st.intTab && !st.intLoaded) { st.intLoaded = true; loadIntelligence(); }
      },
    });
    tabBtns[key] = btn;
    tabs.appendChild(btn);
  });

  const body = h('div', {}, tabs, diagPane, intPane);
  const m = PDC.modal('Model Benchmark Runner', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/benchmarks').then((j) => {
    if (!j.ok) { statusLine.textContent = j.detail || 'Could not load benchmarks.'; return; }
    st.catalog = j.benchmarks || [];
    st.profiles = j.profiles || [];
    st.profileModels = S.status.profile_models || {};
    st.base = j.default_base_dir || '';
    baseIn.value = st.base;
    clear(benchSel);
    st.catalog.forEach((b) => benchSel.appendChild(h('option', { value: b.id, text: b.title })));
    clear(profSel);
    const active = S.status.profile || '';
    const org = PDC.organizeProfiles ? PDC.organizeProfiles(S.status, st.profiles) : { groups: { local: [], hosted: [], image: [] } };
    const localNames = org.groups.local || [];
    const hostedNames = org.groups.hosted || [];
    const names = localNames.concat(hostedNames);
    profSel.appendChild(h('option', { value: '', text: '(default' + (S.status.default_profile ? ': ' + S.status.default_profile : '') + ')' }));
    const addOptGroup = (label, list, isHosted) => {
      if (!list.length) return;
      const og = h('optgroup', { label });
      list.forEach((p) => {
        const tag = isHosted ? ' [hosted]' : '';
        og.appendChild(h('option', { value: p,
          text: p + (st.profileModels[p] ? ' \u00b7 ' + st.profileModels[p] : '') + tag }));
      });
      profSel.appendChild(og);
    };
    addOptGroup(PDC.t('settings.profiles.group.local', null, 'Local'), localNames, false);
    addOptGroup(PDC.t('settings.profiles.group.hosted', null, 'Hosted'), hostedNames, true);
    if (active && names.includes(active)) profSel.value = active;
    else if (localNames.length) profSel.value = localNames[0];
    if (!st.catalog.length) { statusLine.textContent = 'No benchmarks are available.'; return; }
    benchSel.value = st.catalog[0].id;
    refreshDesc();
    showRecent(j.recent || []);
    if (j.last_run) scorecard(j.last_run);
  }).catch(() => { statusLine.textContent = 'Could not load the benchmark catalog.'; });
}

export { openBenchmarks };
