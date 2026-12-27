// pedacito gui view -- WP-9804 measured benchmark evidence badges.
// Pure helpers shared by Settings model cards and the profile editor. No DOM
// globals: the caller passes the h builder and translator t.

export function benchmarkEvidenceFrom(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null;
  var keys = ['benchmark_evidence', 'model_card_evidence', 'cost_benchmark',
    'measured_benchmark_evidence'];
  for (var i = 0; i < keys.length; i++) {
    var v = obj[keys[i]];
    if (v && typeof v === 'object' && !Array.isArray(v)) return v;
  }
  return null;
}

export function benchmarkEvidenceForProfile(name, cal, body, data) {
  var ev = benchmarkEvidenceFrom(cal) || benchmarkEvidenceFrom(body);
  if (ev) return ev;
  if (!name) return null;
  var d = data;
  if (!d) return null;
  var maps = [d.benchmark_evidence, d.model_card_evidence, d.cost_benchmark,
    d.measured_benchmark_evidence];
  for (var i = 0; i < maps.length; i++) {
    var m = maps[i];
    if (m && typeof m === 'object' && !Array.isArray(m)) {
      var hit = benchmarkEvidenceFrom(m[name]);
      if (!hit && m[name] && typeof m[name] === 'object' && !Array.isArray(m[name])) hit = m[name];
      if (hit) return hit;
    }
  }
  return null;
}

export function benchmarkEvidenceMultiplier(ev) {
  if (!ev || typeof ev !== 'object') return null;
  var raw = [ev.effective_multiplier, ev.effective_cost_multiplier, ev.multiplier];
  var sums = [ev.summary];
  var rep = (ev.report && typeof ev.report === 'object') ? ev.report : null;
  if (rep) {
    raw.push(rep.effective_multiplier, rep.effective_cost_multiplier, rep.multiplier);
    if (rep.summary && typeof rep.summary === 'object') sums.push(rep.summary);
  }
  sums.forEach(function (s) {
    if (s && typeof s === 'object') {
      raw.push(s.effective_cost_multiplier, s.effective_multiplier);
    }
  });
  for (var i = 0; i < raw.length; i++) {
    if (raw[i] === null || raw[i] === undefined || raw[i] === '') continue;
    var n = Number(raw[i]);
    if (isFinite(n)) return n;
  }
  return null;
}

export function benchmarkEvidenceInfo(ev, t) {
  if (!ev || typeof ev !== 'object') return null;
  var src = (ev.report && typeof ev.report === 'object') ? ev.report : ev;
  var mult = benchmarkEvidenceMultiplier(ev);
  var measuredAt = String(src.measured_at || ev.measured_at || src.at || ev.at || '').trim();
  var suite = String(src.workload_suite || ev.workload_suite || src.fixture || ev.fixture
    || ev.suite || '').trim();
  var simRaw = (typeof ev.simulated === 'boolean') ? ev.simulated
    : (typeof src.simulated === 'boolean') ? src.simulated : null;
  if (mult == null && !measuredAt && !suite && simRaw == null) return null;
  var label = t('gui.benchcost.label', null, 'Measured benchmark evidence (not a settled invoice)');
  var kind = simRaw === true ? t('gui.benchcost.simulated', null, 'Simulated')
    : simRaw === false ? t('gui.benchcost.measured', null, 'Measured') : '';
  var multText = mult == null ? '' : mult.toFixed(2);
  var kindWord = kind || t('gui.benchcost.measured', null, 'Measured');
  var badgeText = mult != null
    ? t('gui.benchcost.badge_text', { mult: multText, kind: kindWord },
      '\u00d7' + multText + ' \u00b7 ' + kindWord)
    : label;
  var title = t('gui.benchcost.badge_title', {
    mult: multText || '\u2014', kind: kind || '\u2014', label: label,
    suite: suite || '\u2014', at: measuredAt || '\u2014',
  }, 'Effective cost multiplier \u00d7' + (multText || '\u2014') + ' \u2014 ' + label
    + '. Suite: ' + (suite || '\u2014') + ' \u00b7 Measured at: ' + (measuredAt || '\u2014'));
  return { mult: mult, measuredAt: measuredAt, suite: suite, simulated: simRaw,
    label: label, kind: kind, badgeText: badgeText, title: title };
}

export function benchmarkEvidenceChip(info, h) {
  if (!info) return null;
  return h('span', {
    class: 'chip ' + (info.simulated === true ? 'warn' : info.simulated === false ? 'ok' : ''),
    text: info.badgeText,
    title: info.title,
  });
}

export function benchmarkEvidenceLine(info) {
  if (!info) return '';
  var bits = [info.label];
  if (info.kind) bits.push(info.kind);
  if (info.suite) bits.push(info.suite);
  if (info.measuredAt) bits.push(info.measuredAt);
  return bits.join(' \u00b7 ');
}
