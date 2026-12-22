// pedacito gui view -- Unified theme token engine & Theme Manager modal (extracted from app.js).
import { $, PDC, clear, h } from '../app.js';

const THEME_FIELDS = [
  ['bg', 'Background'], ['surface', 'Surface'],
  ['surface_alt', 'Surface alt'], ['text', 'Text'], ['muted', 'Muted text'],
  ['accent', 'Accent'], ['border', 'Border'], ['success', 'Success'],
  ['warning', 'Warning'], ['danger', 'Danger'],
];
const THEME_TOKEN_KEYS = THEME_FIELDS.map((f) => f[0]);

const PRIOR_NORD_CATPPUCCIN = {
  name: 'catppuccin-mocha',
  tokens: {
    bg: '#181825', surface: '#1e1e2e', surface_alt: '#24243a',
    text: '#cdd6f4', muted: '#a6adc8', accent: '#89b4fa',
    border: '#313244', success: '#a6e3a1', warning: '#f9e2af',
    danger: '#f38ba8',
  },
};

function expandThemeHex(value) {
  let text = String(value || '').trim();
  if (!text.startsWith('#')) text = '#' + text;
  if (/^#[0-9a-f]{3}$/i.test(text)) {
    text = '#' + text.slice(1).split('').map((c) => c + c).join('');
  }
  return /^#[0-9a-f]{6}$/i.test(text) ? text.toLowerCase() : null;
}

function hexToRgb(hex) {
  const clean = expandThemeHex(hex);
  if (!clean) return [0, 0, 0];
  const raw = clean.slice(1);
  return [
    parseInt(raw.slice(0, 2), 16),
    parseInt(raw.slice(2, 4), 16),
    parseInt(raw.slice(4, 6), 16),
  ];
}

function relativeLuminance(hex) {
  const [r, g, b] = hexToRgb(hex).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(a, b) {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  const hi = Math.max(la, lb);
  const lo = Math.min(la, lb);
  return (hi + 0.05) / (lo + 0.05);
}

function rgbToHls(r, g, b) {
  const maxc = Math.max(r, g, b);
  const minc = Math.min(r, g, b);
  const sumc = maxc + minc;
  const rangec = maxc - minc;
  const l = sumc / 2.0;
  if (minc === maxc) return [0.0, l, 0.0];
  const s = l <= 0.5 ? rangec / sumc : rangec / (2.0 - sumc);
  const rc = (maxc - r) / rangec;
  const gc = (maxc - g) / rangec;
  const bc = (maxc - b) / rangec;
  let hVal = 0.0;
  if (r === maxc) hVal = bc - gc;
  else if (g === maxc) hVal = 2.0 + rc - bc;
  else hVal = 4.0 + gc - rc;
  hVal = (hVal / 6.0) % 1.0;
  if (hVal < 0) hVal += 1.0;
  return [hVal, l, s];
}

function _v(m1, m2, hue) {
  let hVal = hue % 1.0;
  if (hVal < 0) hVal += 1.0;
  if (hVal < 1.0 / 6.0) return m1 + (m2 - m1) * hVal * 6.0;
  if (hVal < 0.5) return m2;
  if (hVal < 2.0 / 3.0) return m1 + (m2 - m1) * (2.0 / 3.0 - hVal) * 6.0;
  return m1;
}

function hlsToRgb(hVal, l, s) {
  if (s === 0.0) return [l, l, l];
  const m2 = l <= 0.5 ? l * (1.0 + s) : l + s - l * s;
  const m1 = 2.0 * l - m2;
  return [
    _v(m1, m2, hVal + 1.0 / 3.0),
    _v(m1, m2, hVal),
    _v(m1, m2, hVal - 1.0 / 3.0),
  ];
}

function _toHexByte(c) {
  const n = Math.max(0, Math.min(255, Math.round(c * 255)));
  return n.toString(16).padStart(2, '0');
}

function _deriveFromHls(hVal, lightness, s) {
  const cl = Math.min(1.0, Math.max(0.0, lightness));
  const cs = Math.min(1.0, Math.max(0.0, s));
  const ch = ((hVal % 1.0) + 1.0) % 1.0;
  const [r, g, b] = hlsToRgb(ch, cl, cs);
  return '#' + _toHexByte(r) + _toHexByte(g) + _toHexByte(b);
}

function _meets(color, surfaces, ratio) {
  for (let i = 0; i < surfaces.length; i++) {
    if (contrastRatio(color, surfaces[i]) < ratio) return false;
  }
  return true;
}

function _derivePushLightness(color, surfaces, ratio, lighter) {
  if (_meets(color, surfaces, ratio)) return color;
  const [r, g, b] = hexToRgb(color);
  const [hVal, lightness, s] = rgbToHls(r / 255, g / 255, b / 255);
  const steps = 2048;
  const end = lighter ? steps : 0;
  const endColor = _deriveFromHls(hVal, end / steps, s);
  if (!_meets(endColor, surfaces, ratio)) return lighter ? '#ffffff' : '#000000';
  let failing = Math.round(lightness * steps);
  let passing = end;
  while (Math.abs(passing - failing) > 1) {
    const mid = Math.floor((failing + passing) / 2);
    if (_meets(_deriveFromHls(hVal, mid / steps, s), surfaces, ratio)) passing = mid;
    else failing = mid;
  }
  return _deriveFromHls(hVal, passing / steps, s);
}

function mixHex(a, b, pctA) {
  const [ra, ga, ba] = hexToRgb(a);
  const [rb, gb, bb] = hexToRgb(b);
  const t = Math.max(0.0, Math.min(1.0, Number(pctA) / 100.0));
  const r = Math.round(ra * t + rb * (1.0 - t));
  const g = Math.round(ga * t + gb * (1.0 - t));
  const bl = Math.round(ba * t + bb * (1.0 - t));
  return '#' + r.toString(16).padStart(2, '0')
    + g.toString(16).padStart(2, '0')
    + bl.toString(16).padStart(2, '0');
}

function themeContrast(hex, darkInk, lightInk) {
  const clean = expandThemeHex(hex);
  if (!clean) return '#ffffff';
  const dInk = darkInk || '#111111';
  const lInk = lightInk || '#ffffff';
  return contrastRatio(dInk, clean) >= contrastRatio(lInk, clean) ? dInk : lInk;
}

function _hoverFill(fill, fg, pct, target) {
  if (relativeLuminance(fg) > 0.5) {
    const cand = mixHex('#000000', fill, pct);
    if (contrastRatio(cand, fg) >= target) return cand;
    if (relativeLuminance(fill) < 0.02) {
      const alt = mixHex('#ffffff', fill, pct);
      if (contrastRatio(alt, fg) >= target) return alt;
    }
  } else {
    if (relativeLuminance(fill) < 0.72) {
      const cand = mixHex('#ffffff', fill, pct);
      if (contrastRatio(cand, fg) >= target) return cand;
    }
    const cand = mixHex('#000000', fill, pct);
    if (contrastRatio(cand, fg) >= target) return cand;
  }
  return fill;
}

function _normalizeTokens(t) {
  const out = {};
  THEME_TOKEN_KEYS.forEach((k) => {
    out[k] = expandThemeHex(t && t[k]) || '#000000';
  });
  return out;
}

// High-contrast (WCAG AAA) transform, mirroring pedacito/themes.py.
const HC_TEXT_MIN_RATIO = 7.0;
const HC_BORDER_MIN_RATIO = 3.0;
const HC_TEXT_TOKENS = ['text', 'muted', 'accent', 'success', 'warning', 'danger'];
const HC_SURFACES = ['bg', 'surface', 'surface_alt'];
const HC_DARK_SURFACE_CAPS = { bg: 0.02, surface: 0.06, surface_alt: 0.12 };
const HC_LIGHT_SURFACE_FLOORS = { bg: 0.98, surface: 0.95, surface_alt: 0.88 };
const HC_LIGHTNESS_SLACK = 0.005;
const HC_POLARITY_LUMINANCE = 0.179;

function _pyRound(value) {
  // Python round() uses round-half-to-even; channels are in [0, 1].
  const floor = Math.floor(value);
  const diff = value - floor;
  if (diff > 0.5) return floor + 1;
  if (diff < 0.5) return floor;
  return floor % 2 === 0 ? floor : floor + 1;
}

function _fromHlsRounded(hVal, lightness, s) {
  const cl = Math.min(1.0, Math.max(0.0, lightness));
  const cs = Math.min(1.0, Math.max(0.0, s));
  const [r, g, b] = hlsToRgb(hVal, cl, cs);
  const byte = (c) => Math.max(0, Math.min(255, _pyRound(c * 255))).toString(16).padStart(2, '0');
  return '#' + byte(r) + byte(g) + byte(b);
}

function _clampSurface(color, cap, floor) {
  const [r, g, b] = hexToRgb(color);
  const [hVal, lightness, s] = rgbToHls(r / 255, g / 255, b / 255);
  let target = lightness;
  if (cap !== null && cap !== undefined && lightness > cap + HC_LIGHTNESS_SLACK) target = cap;
  if (floor !== null && floor !== undefined && lightness < floor - HC_LIGHTNESS_SLACK) target = floor;
  return target === lightness ? color : _fromHlsRounded(hVal, target, s);
}

function _pushLightnessHC(color, surfaces, ratio, lighter) {
  if (_meets(color, surfaces, ratio)) return color;
  const [r, g, b] = hexToRgb(color);
  const [hVal, lightness, s] = rgbToHls(r / 255, g / 255, b / 255);
  const end = lighter ? 1.0 : 0.0;
  const endColor = _fromHlsRounded(hVal, end, s);
  if (!_meets(endColor, surfaces, ratio)) return lighter ? '#ffffff' : '#000000';
  let failing = lightness;
  let passing = end;
  for (let i = 0; i < 48; i++) {
    const mid = (failing + passing) / 2;
    if (_meets(_fromHlsRounded(hVal, mid, s), surfaces, ratio)) passing = mid;
    else failing = mid;
  }
  return _fromHlsRounded(hVal, passing, s);
}

function toHighContrast(rawTokens) {
  const clean = _normalizeTokens(rawTokens);
  const dark = relativeLuminance(clean.bg) < HC_POLARITY_LUMINANCE;
  const out = { ...clean };
  HC_SURFACES.forEach((key) => {
    if (dark) out[key] = _clampSurface(clean[key], HC_DARK_SURFACE_CAPS[key], null);
    else out[key] = _clampSurface(clean[key], null, HC_LIGHT_SURFACE_FLOORS[key]);
  });
  const surfaces = HC_SURFACES.map((key) => out[key]);
  HC_TEXT_TOKENS.forEach((key) => {
    out[key] = _pushLightnessHC(clean[key], surfaces, HC_TEXT_MIN_RATIO, dark);
  });
  out.border = _pushLightnessHC(clean.border, surfaces, HC_BORDER_MIN_RATIO, dark);
  const result = {};
  THEME_TOKEN_KEYS.forEach((key) => { result[key] = out[key]; });
  return result;
}

function themeCssProperties(rawTokens, highContrast) {
  const t = _normalizeTokens(rawTokens);
  const hc = !!highContrast;
  const bgLum = relativeLuminance(t.bg);
  const isDark = bgLum < 0.179;
  const target = hc ? 7.0 : 4.5;
  const darkInk = hc ? '#000000' : (bgLum < 0.012 ? t.bg : '#111111');
  const lightInk = '#ffffff';
  const surfs = [t.bg, t.surface, t.surface_alt];

  const accentFg = themeContrast(t.accent, darkInk, lightInk);
  const dangerFg = themeContrast(t.danger, darkInk, lightInk);
  const accentHover = _hoverFill(t.accent, accentFg, 16, target);
  const accentActive = _hoverFill(t.accent, accentFg, 28, target);
  const dangerHover = _hoverFill(t.danger, dangerFg, 14, target);
  const dangerActive = _hoverFill(t.danger, dangerFg, 26, target);

  let accentSoft;
  let hoverBg;
  let activeBg;
  if (hc) {
    accentSoft = t.surface_alt;
    hoverBg = t.surface_alt;
    activeBg = t.surface_alt;
  } else {
    let baseSoft = t.surface;
    if (!isDark) {
      baseSoft = relativeLuminance(t.bg) > relativeLuminance(t.surface) ? t.bg : t.surface;
    }
    let pct = isDark ? 20 : 10;
    accentSoft = mixHex(t.accent, baseSoft, pct);
    while (pct > 4 && contrastRatio(t.text, accentSoft) < target) {
      pct -= 2;
      accentSoft = mixHex(t.accent, baseSoft, pct);
    }
    let hpct = 10;
    hoverBg = mixHex(t.accent, t.surface_alt, hpct);
    while (hpct > 4 && Math.min(
      contrastRatio(t.text, hoverBg),
      contrastRatio(t.muted, hoverBg)
    ) < target) {
      hpct -= 2;
      hoverBg = mixHex(t.accent, t.surface_alt, hpct);
    }
    let apct = 16;
    activeBg = mixHex(t.accent, t.surface_alt, apct);
    while (apct > 6 && contrastRatio(t.text, activeBg) < target) {
      apct -= 2;
      activeBg = mixHex(t.accent, t.surface_alt, apct);
    }
  }

  const allSurfs = surfs.concat([accentSoft, hoverBg, activeBg]);
  const accentText = _derivePushLightness(t.accent, allSurfs, target, isDark);
  const selectedFg = accentText;
  const dangerText = _derivePushLightness(t.danger, surfs, target, isDark);
  const successText = _derivePushLightness(t.success, surfs, target, isDark);
  const warningText = _derivePushLightness(t.warning, surfs, target, isDark);

  const focusRing = _derivePushLightness(t.accent, surfs, hc ? 4.55 : 3.05, isDark);
  const controlBorder = _derivePushLightness(t.border, surfs, 3.05, isDark);
  const line2 = _derivePushLightness(mixHex(t.text, t.border, 22), surfs, 3.05, isDark);
  const divider = t.border;

  let btnBg;
  let btnHover;
  let btnActive;
  if (hc) {
    btnBg = t.surface_alt;
    btnHover = t.surface_alt;
    btnActive = t.surface;
  } else if (isDark) {
    btnBg = mixHex('#ffffff', t.surface_alt, 7);
    btnHover = hoverBg;
    btnActive = activeBg;
  } else {
    btnBg = mixHex(t.surface, t.bg, 60);
    btnHover = accentSoft;
    btnActive = activeBg;
  }
  const btnBorder = controlBorder;
  const panel3 = isDark
    ? mixHex(t.text, t.surface_alt, 6)
    : mixHex(t.border, t.surface_alt, 35);

  const termBg = t.bg;
  const termText = t.text;
  const codeBg = t.surface;
  const addBg = _derivePushLightness(t.success, ['#ffffff'], target, false);
  const delBg = _derivePushLightness(t.danger, ['#ffffff'], target, false);

  const termSurfs = surfs.concat([termBg]);
  const cyan = _derivePushLightness(isDark ? '#39c5cf' : '#0e7490', termSurfs, target, isDark);
  const rep = _derivePushLightness(isDark ? '#bc8cff' : '#6d28d9', termSurfs, target, isDark);
  const ansi4 = _derivePushLightness(isDark ? '#79c0ff' : '#0969da', termSurfs, target, isDark);
  const ansi5 = _derivePushLightness(isDark ? '#d2a8ff' : '#8250df', termSurfs, target, isDark);
  const ansi6 = _derivePushLightness(isDark ? '#56d4dd' : '#007a78', termSurfs, target, isDark);

  return {
    '--bg': t.bg,
    '--surface': t.surface,
    '--surface-alt': t.surface_alt,
    '--text': t.text,
    '--muted': t.muted,
    '--accent': t.accent,
    '--border': t.border,
    '--success': t.success,
    '--warning': t.warning,
    '--danger': t.danger,
    '--panel': t.surface,
    '--panel2': t.surface_alt,
    '--panel3': panel3,
    '--line': t.border,
    '--line2': line2,
    '--divider': divider,
    '--control-border': controlBorder,
    '--focus-ring': focusRing,
    '--soft': t.surface_alt,
    '--ok': t.success,
    '--err': t.danger,
    '--warn': t.warning,
    '--accent-soft': accentSoft,
    '--selected-bg': accentSoft,
    '--selected-fg': selectedFg,
    '--hover-bg': hoverBg,
    '--active-bg': activeBg,
    '--accent-fg': accentFg,
    '--accent-hover': accentHover,
    '--accent-active': accentActive,
    '--accent-text': accentText,
    '--danger-fg': dangerFg,
    '--danger-hover': dangerHover,
    '--danger-active': dangerActive,
    '--danger-text': dangerText,
    '--success-text': successText,
    '--warning-text': warningText,
    '--btn-bg': btnBg,
    '--btn-hover': btnHover,
    '--btn-active': btnActive,
    '--btn-border': btnBorder,
    '--cyan': cyan,
    '--rep': rep,
    '--add-bg': addBg,
    '--del-bg': delBg,
    '--term-bg': termBg,
    '--term-text': termText,
    '--code-bg': codeBg,
    '--ansi-0': t.muted,
    '--ansi-1': dangerText,
    '--ansi-2': successText,
    '--ansi-3': warningText,
    '--ansi-4': ansi4,
    '--ansi-5': ansi5,
    '--ansi-6': ansi6,
    '--ansi-7': t.text,
  };
}

const THEME_CSS_KEYS = Object.keys(themeCssProperties({
  bg: '#000000', surface: '#000000', surface_alt: '#000000',
  text: '#000000', muted: '#000000', accent: '#000000',
  border: '#000000', success: '#000000', warning: '#000000',
  danger: '#000000',
}));

function auditThemeDraft(rawTokens, highContrast) {
  const hc = !!highContrast;
  const t = hc ? toHighContrast(rawTokens) : _normalizeTokens(rawTokens);
  const css = themeCssProperties(t, hc);
  const textMin = hc ? 7.0 : 4.5;
  const uiMin = 3.0;
  const checks = [];
  const surfs = [['bg', t.bg], ['surface', t.surface], ['surface_alt', t.surface_alt]];
  surfs.forEach(([sname, shex]) => {
    ['text', 'muted'].forEach((tok) => {
      checks.push({ pair: tok + ' on ' + sname, fg: t[tok], bg: shex, min: textMin });
    });
    checks.push({ pair: 'accent_text on ' + sname, fg: css['--accent-text'], bg: shex, min: textMin });
    checks.push({ pair: 'danger_text on ' + sname, fg: css['--danger-text'], bg: shex, min: textMin });
    checks.push({ pair: 'success_text on ' + sname, fg: css['--success-text'], bg: shex, min: textMin });
    checks.push({ pair: 'warning_text on ' + sname, fg: css['--warning-text'], bg: shex, min: textMin });
    checks.push({ pair: 'focus_ring on ' + sname, fg: css['--focus-ring'], bg: shex, min: uiMin });
    checks.push({ pair: 'control_border on ' + sname, fg: css['--control-border'], bg: shex, min: uiMin });
    checks.push({ pair: 'line2 on ' + sname, fg: css['--line2'], bg: shex, min: uiMin });
  });
  checks.push(
    { pair: 'accent_fg on accent', fg: css['--accent-fg'], bg: t.accent, min: textMin },
    { pair: 'accent_fg on accent_hover', fg: css['--accent-fg'], bg: css['--accent-hover'], min: textMin },
    { pair: 'accent_fg on accent_active', fg: css['--accent-fg'], bg: css['--accent-active'], min: textMin },
    { pair: 'danger_fg on danger', fg: css['--danger-fg'], bg: t.danger, min: textMin },
    { pair: 'danger_fg on danger_hover', fg: css['--danger-fg'], bg: css['--danger-hover'], min: textMin },
    { pair: 'danger_fg on danger_active', fg: css['--danger-fg'], bg: css['--danger-active'], min: textMin },
    { pair: 'text on selected_bg', fg: t.text, bg: css['--selected-bg'], min: textMin },
    { pair: 'selected_fg on selected_bg', fg: css['--selected-fg'], bg: css['--selected-bg'], min: textMin },
    { pair: 'text on hover_bg', fg: t.text, bg: css['--hover-bg'], min: textMin },
    { pair: 'text on active_bg', fg: t.text, bg: css['--active-bg'], min: textMin },
    { pair: 'text on btn_bg', fg: t.text, bg: css['--btn-bg'], min: textMin },
    { pair: 'text on btn_hover', fg: t.text, bg: css['--btn-hover'], min: textMin },
    { pair: 'white on add_bg', fg: '#ffffff', bg: css['--add-bg'], min: textMin },
    { pair: 'white on del_bg', fg: '#ffffff', bg: css['--del-bg'], min: textMin },
    { pair: 'cyan on term_bg', fg: css['--cyan'], bg: css['--term-bg'], min: textMin },
    { pair: 'rep on term_bg', fg: css['--rep'], bg: css['--term-bg'], min: textMin },
    { pair: 'ansi_4 on term_bg', fg: css['--ansi-4'], bg: css['--term-bg'], min: textMin },
    { pair: 'ansi_5 on term_bg', fg: css['--ansi-5'], bg: css['--term-bg'], min: textMin },
    { pair: 'ansi_6 on term_bg', fg: css['--ansi-6'], bg: css['--term-bg'], min: textMin }
  );
  return checks.map((c) => {
    const ratio = contrastRatio(c.fg, c.bg);
    return { pair: c.pair, fg: c.fg, bg: c.bg, ratio, min: c.min, ok: ratio >= c.min };
  });
}

function applyThemeTokens(tokens, name, opts) {
  if (!tokens) return;
  const o = opts || {};
  const persist = o.persist !== false;
  const highContrast = !!o.highContrast;
  const css = themeCssProperties(tokens, highContrast);
  const root = document.documentElement;
  Object.keys(css).forEach((key) => {
    if (css[key]) root.style.setProperty(key, css[key]);
  });
  const scheme = relativeLuminance(tokens.bg || '#000000') >= 0.179 ? 'light' : 'dark';
  root.style.colorScheme = scheme;
  root.dataset.scheme = scheme;
  root.dataset.themeName = name || '';
  const btn = $('themeBtn');
  if (btn && name) btn.title = 'theme: ' + name + ' \u2014 open the Theme Manager';
  if (persist) {
    try {
      localStorage.setItem('pedacito_theme_tokens', JSON.stringify(tokens));
      localStorage.setItem('pedacito_theme_css', JSON.stringify(css));
      localStorage.setItem('pedacito_theme_name', name || '');
    } catch (err) {}
  }
}

function clearThemeTokens() {
  const root = document.documentElement;
  THEME_CSS_KEYS.forEach((key) => root.style.removeProperty(key));
  root.style.colorScheme = '';
  root.removeAttribute('data-scheme');
  try {
    localStorage.removeItem('pedacito_theme_tokens');
    localStorage.removeItem('pedacito_theme_css');
    localStorage.removeItem('pedacito_theme_name');
  } catch (err) {}
}

function snapshotThemeState() {
  const root = document.documentElement;
  const inlineCss = {};
  THEME_CSS_KEYS.forEach((key) => {
    const v = root.style.getPropertyValue(key);
    if (v) inlineCss[key] = v;
  });
  const btn = $('themeBtn');
  return {
    dataTheme: root.getAttribute('data-theme'),
    dataScheme: root.getAttribute('data-scheme'),
    dataHighContrast: root.getAttribute('data-high-contrast'),
    themeName: root.dataset.themeName || '',
    colorScheme: root.style.colorScheme || '',
    inlineCss,
    btnTitle: btn ? btn.title : '',
  };
}

function snapshotThemeStorage() {
  const out = {};
  ['pedacito_theme', 'pedacito_theme_tokens', 'pedacito_theme_css',
   'pedacito_theme_name'].forEach((key) => {
    try { out[key] = localStorage.getItem(key); } catch (err) { out[key] = null; }
  });
  return out;
}

function restoreThemeStorage(snap) {
  if (!snap) return;
  Object.keys(snap).forEach((key) => {
    try {
      if (snap[key] === null || snap[key] === undefined) localStorage.removeItem(key);
      else localStorage.setItem(key, snap[key]);
    } catch (err) {}
  });
}

function restoreThemeSnapshot(snap) {
  if (!snap) return;
  const root = document.documentElement;
  THEME_CSS_KEYS.forEach((key) => root.style.removeProperty(key));
  Object.keys(snap.inlineCss || {}).forEach((key) => {
    root.style.setProperty(key, snap.inlineCss[key]);
  });
  root.style.colorScheme = snap.colorScheme || '';
  if (snap.dataTheme) root.setAttribute('data-theme', snap.dataTheme);
  else root.removeAttribute('data-theme');
  if (snap.dataScheme) root.setAttribute('data-scheme', snap.dataScheme);
  else root.removeAttribute('data-scheme');
  if (snap.dataHighContrast) root.setAttribute('data-high-contrast', snap.dataHighContrast);
  else root.removeAttribute('data-high-contrast');
  root.dataset.themeName = snap.themeName || '';
  const btn = $('themeBtn');
  if (btn && snap.btnTitle) btn.title = snap.btnTitle;
}

function openThemeManagerModal(showThemeManager) {
  PDC.api('/api/themes').then((j) => {
    if (!j || !j.ok) {
      PDC.toast('Could not load themes: ' + ((j && j.detail) || 'server error'), true);
      return;
    }
    showThemeManager(j);
  }).catch(() => PDC.toast('Could not load themes (server unreachable).', true));
}

function buildThemeManagerUI(initial, st, callbacks) {
  const tFn = (k, vars, fb) => (PDC && typeof PDC.t === 'function' ? PDC.t(k, vars, fb) : fb);
  const grid = h('div', { class: 'theme-grid', id: 'themeGrid' });
  const editor = h('div', { class: 'theme-editor' });
  const status = h('div', { class: 'theme-status', id: 'themeStatus' });
  const nameInp = h('input', {
    type: 'text', class: 'theme-name',
    id: 'themeName', placeholder: tFn('gui.theme.custom_name_ph', null, 'custom theme name'),
    spellcheck: 'false', autocomplete: 'off',
  });
  const rows = {};
  let committed = snapshotThemeState();
  const openedSnap = snapshotThemeState();
  const openedStorage = snapshotThemeStorage();
  st.hasDraft = false;

  const valBadge = h('span', { class: 'theme-val-badge ok', id: 'themeValBadge' });
  const valList = h('ul', { class: 'theme-val-list', id: 'themeValList' });
  const valBox = h('div', { class: 'theme-validation', id: 'themeValidation' },
    h('div', { class: 'theme-val-head' },
      h('span', { text: tFn('gui.theme.contrast_title', null, 'WCAG contrast check') }),
      valBadge),
    valList);

  const previewCard = h('div', { class: 'theme-preview-card', id: 'themePreview' },
    h('div', { class: 'tp-tabs' },
      h('span', { class: 'tp-tab on', text: tFn('gui.theme.sample_tab_active', null, 'Selected tab') }),
      h('span', { class: 'tp-tab', text: tFn('gui.theme.sample_tab_idle', null, 'Files') })),
    h('div', { class: 'tp-chat' },
      h('div', { class: 'tp-msg user', text: tFn('gui.theme.sample_user', null, 'Check theme contrast & hover states') }),
      h('div', { class: 'tp-msg assistant' },
        h('span', { text: tFn('gui.theme.sample_assistant', null, 'Tokens verified. ') }),
        h('span', { class: 'tp-link', text: tFn('gui.theme.sample_link', null, 'View diff') }),
        ' ',
        h('span', { class: 'tp-muted', text: '12:04' }))),
    h('div', { class: 'tp-btns' },
      h('button', { type: 'button', class: 'primary small', text: tFn('gui.theme.sample_primary', null, 'Primary') }),
      h('button', { type: 'button', class: 'small', text: tFn('gui.theme.sample_secondary', null, 'Secondary') }),
      h('button', { type: 'button', class: 'danger small', text: tFn('gui.theme.sample_danger', null, 'Delete') })),
    h('div', { class: 'tp-statuses' },
      h('span', { class: 'tp-st ok', text: tFn('gui.theme.sample_ok', null, 'Pass') }),
      h('span', { class: 'tp-st warn', text: tFn('gui.theme.sample_warn', null, 'Warn') }),
      h('span', { class: 'tp-st err', text: tFn('gui.theme.sample_err', null, 'Error') })),
    h('div', { class: 'tp-diff' },
      h('div', { class: 'tp-diff-line tp-diff-del', text: '- const fg = oldThreshold(bg);' }),
      h('div', { class: 'tp-diff-line tp-diff-add', text: '+ const fg = wcagLuminance(bg);' })),
    h('div', { class: 'tp-term' },
      h('span', { class: 'tp-ansi4', text: 'src/themes.py' }),
      h('span', { class: 'tp-ansi5', text: 'def derive()' }),
      h('span', { class: 'tp-ansi6', text: '4.5:1 AA' })));

  const say = (text, tone) => {
    status.textContent = text || '';
    status.className = 'theme-status' + (tone ? ' ' + tone : '');
  };

  function updatePreviewCardStyles(tokens, hcOn) {
    const eff = hcOn ? toHighContrast(tokens) : tokens;
    const css = themeCssProperties(eff, !!hcOn);
    Object.keys(css).forEach((k) => {
      previewCard.style.setProperty(k, css[k]);
    });
  }

  function updateValidation() {
    const hcOn = !!(hcChk && hcChk.checked);
    const eff = hcOn ? toHighContrast(st.draft) : st.draft;
    const results = auditThemeDraft(eff, hcOn);
    const failing = results.filter((r) => !r.ok);
    clear(valList);
    if (!failing.length) {
      valBadge.textContent = hcOn
        ? tFn('gui.theme.val_aaa_ok', null, 'WCAG AAA OK')
        : tFn('gui.theme.val_aa_ok', null, 'WCAG AA OK');
      valBadge.className = 'theme-val-badge ok';
      valList.appendChild(h('li', { class: 'muted small-text',
        text: tFn('gui.theme.val_none', null, 'All checked color pairs meet contrast requirements.') }));
    } else {
      valBadge.textContent = tFn('gui.theme.val_fail_count', { count: failing.length },
        failing.length + ' failing pair(s)');
      valBadge.className = 'theme-val-badge warn';
      failing.forEach((f) => {
        valList.appendChild(h('li', { class: 'theme-val-item' },
          h('span', { text: f.pair }),
          h('span', { class: 'tp-ratio',
            text: f.ratio.toFixed(2) + ':1 < ' + f.min.toFixed(1) + ':1' })));
      });
    }
    updatePreviewCardStyles(eff, hcOn);
  }

  const previewDraft = () => {
    const hcOn = !!(hcChk && hcChk.checked);
    const eff = hcOn ? toHighContrast(st.draft) : st.draft;
    st.hasDraft = true;
    document.documentElement.removeAttribute('data-theme');
    applyThemeTokens(eff, nameInp.value.trim() || st.selected, {
      persist: false,
      highContrast: hcOn,
    });
    updateValidation();
  };

  const restoreCommitted = () => {
    restoreThemeSnapshot(committed);
    st.hasDraft = false;
  };

  // Cancel rolls the whole Theme Manager session back to the palette that
  // was active when it opened, including any preset/theme clicks that were
  // persisted live while previewing and the DOM/localStorage snapshot.
  const restoreOpened = () => {
    st.hasDraft = false;
    const openedGui = String((initial && initial.gui_theme) || '');
    const openedActive = String((initial && initial.active_theme) || '');
    const openedHc = !!(initial && initial.high_contrast);
    let chain = Promise.resolve();
    if (openedGui) {
      chain = chain.then(() => PDC.api('/api/settings/theme', {
        gui_theme: openedGui,
      }));
    }
    if (openedActive && openedActive !== openedGui) {
      chain = chain.then(() => PDC.api('/api/themes/select', {
        name: openedActive,
      }));
    }
    chain = chain.then(() => {
      const hcNow = document.documentElement.getAttribute('data-high-contrast') === 'true';
      if (openedHc !== hcNow && callbacks.setHighContrast) {
        return callbacks.setHighContrast(openedHc);
      }
      return null;
    });
    return chain.catch(() => {}).then(() => {
      restoreThemeSnapshot(openedSnap);
      restoreThemeStorage(openedStorage);
      if (callbacks.loadActiveTheme) {
        const p = callbacks.loadActiveTheme();
        if (p && typeof p.catch === 'function') p.catch(() => {});
      }
    });
  };

  const updateCommitted = () => {
    committed = snapshotThemeState();
    st.hasDraft = false;
  };

  function syncInputs(tokens) {
    THEME_FIELDS.forEach(([key]) => {
      if (!rows[key]) return;
      rows[key].color.value = tokens[key] || '#000000';
      rows[key].text.value = tokens[key] || '';
    });
    updateValidation();
  }

  THEME_FIELDS.forEach(([key, label]) => {
    const color = h('input', { type: 'color', value: st.draft[key] || '#000000', title: label });
    const text = h('input', { type: 'text', value: st.draft[key] || '', spellcheck: 'false', autocomplete: 'off' });
    color.addEventListener('input', () => {
      text.value = color.value;
      st.draft[key] = color.value;
      previewDraft();
    });
    text.addEventListener('input', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        color.value = value;
        st.draft[key] = value;
        previewDraft();
      }
    });
    text.addEventListener('blur', () => {
      const value = expandThemeHex(text.value);
      if (value) {
        text.value = value;
        color.value = value;
        st.draft[key] = value;
        previewDraft();
      } else {
        text.value = st.draft[key] || '';
      }
    });
    rows[key] = { color, text };
    editor.append(h('div', { class: 'theme-row' },
      h('span', { class: 'theme-key', text: label }), color, text));
  });

  const delBtn = h('button', {
    class: 'danger', text: tFn('gui.theme.delete_btn', null, 'Delete Custom Theme'), id: 'themeDelete',
    onclick: () => {
      const name = nameInp.value.trim() || st.selected;
      if (st.builtin.has(name) || !st.themes[name] || (st.builtin.has(st.selected) && name === st.selected)) {
        say('Built-in presets cannot be deleted.', 'err');
        return;
      }
      PDC.confirm('Delete the custom theme \u201c' + name + '\u201d?', 'Delete', true).then((ok) => {
        if (!ok) return;
        PDC.api('/api/themes/delete', { name }).then((j) => {
          if (!j || !j.ok) { say((j && j.detail) || 'Could not delete theme.', 'err'); return; }
          st.themes = j.themes || st.themes;
          st.builtin = new Set(j.builtin_names || []);
          st.active = j.active_theme;
          st.project = j.project_theme || null;
          st.selected = j.active_theme;
          st.draft = { ...(st.themes[st.selected] || {}) };
          nameInp.value = st.builtin.has(st.selected) ? '' : st.selected;
          callbacks.applyThemePayload(j, true);
          st.mode = st.cssSchemes && st.cssSchemes.indexOf(st.active) >= 0 ? 'css' : 'engine';
          if (st.mode === 'css') st.cssActive = st.active;
          updateCommitted();
          syncInputs(st.draft);
          callbacks.renderGrid();
          delBtn.disabled = st.builtin.has(st.selected);
          say('Deleted ' + name + '. Active: ' + st.selected + '.', 'ok');
        }).catch(() => say('Could not delete theme.', 'err'));
      });
    },
  });

  const saveBtn = h('button', {
    class: 'primary', text: tFn('gui.theme.save_btn', null, 'Save Custom Theme'), id: 'themeSave',
    onclick: () => {
      const name = nameInp.value.trim();
      if (!name) { say('Enter a custom theme name first.', 'err'); nameInp.focus(); return; }
      const tokens = {};
      for (const key of THEME_TOKEN_KEYS) {
        const value = expandThemeHex(st.draft[key]);
        if (!value) { say('Invalid color for ' + key + '.', 'err'); return; }
        tokens[key] = value;
      }
      PDC.api('/api/themes/save', { name, tokens }).then((j) => {
        if (!j || !j.ok) {
          restoreCommitted();
          say((j && j.detail) || 'Could not save theme.', 'err');
          return;
        }
        st.themes = j.themes || st.themes;
        st.builtin = new Set(j.builtin_names || []);
        st.active = j.active_theme;
        st.project = j.project_theme || null;
        st.selected = j.active_theme;
        st.draft = { ...(st.themes[st.selected] || tokens) };
        nameInp.value = st.selected;
        callbacks.applyThemePayload(j, true);
        st.mode = 'engine';
        st.cssActive = '';
        updateCommitted();
        syncInputs(st.draft);
        callbacks.renderGrid();
        delBtn.disabled = false;
        say('Saved and activated ' + st.selected + '.', 'ok');
      }).catch(() => {
        restoreCommitted();
        say('Could not save theme.', 'err');
      });
    },
  });

  const importBox = h('textarea', {
    class: 'theme-import', id: 'themeImport',
    placeholder: '{"name":"my-theme","tokens":{"bg":"#101418", ...}}\nor just the ten-token object',
    spellcheck: 'false',
  });
  const importBtn = h('button', {
    text: tFn('gui.theme.import_btn', null, 'Import / Paste JSON'), id: 'themeImportBtn',
    onclick: () => {
      try {
        const parsed = JSON.parse(importBox.value || '{}');
        const tokens = parsed.tokens || parsed.theme || parsed;
        const clean = {};
        for (const key of THEME_TOKEN_KEYS) {
          const value = expandThemeHex(tokens[key]);
          if (!value) throw new Error('missing or invalid ' + key);
          clean[key] = value;
        }
        st.draft = clean;
        if (parsed.name) nameInp.value = String(parsed.name);
        syncInputs(clean);
        previewDraft();
        say('Imported palette \u2014 review it, then Save Custom Theme.', 'ok');
      } catch (err) {
        say('Could not import: ' + (err && err.message ? err.message : 'invalid JSON'), 'err');
      }
    },
  });
  const exportBtn = h('button', {
    text: tFn('gui.theme.export_btn', null, 'Export JSON'), id: 'themeExportBtn',
    onclick: () => {
      const exportName = nameInp.value.trim() || st.selected || 'custom-theme';
      const tokens = _normalizeTokens(st.draft);
      const jsonText = JSON.stringify({ name: exportName, tokens }, null, 2);
      importBox.value = jsonText;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(jsonText).catch(() => {});
      }
      say(tFn('gui.theme.exported', { name: exportName }, 'Exported JSON for ' + exportName + '.'), 'ok');
    },
  });
  const loadPriorNordBtn = h('button', {
    class: 'small ghost',
    text: tFn('gui.theme.prior_nord_btn', null, 'Load prior Nord (Catppuccin)'),
    id: 'themePriorNordBtn',
    onclick: () => {
      const jsonText = JSON.stringify(PRIOR_NORD_CATPPUCCIN, null, 2);
      importBox.value = jsonText;
      st.draft = { ...PRIOR_NORD_CATPPUCCIN.tokens };
      nameInp.value = PRIOR_NORD_CATPPUCCIN.name;
      syncInputs(st.draft);
      previewDraft();
      say('Imported palette \u2014 review it, then Save Custom Theme.', 'ok');
    },
  });

  const hcChk = h('input', { type: 'checkbox', id: 'themeHighContrast', checked: !!initial.high_contrast });
  hcChk.addEventListener('change', () => {
    const on = !!hcChk.checked;
    say(on ? 'Turning on high contrast\u2026' : 'Turning off high contrast\u2026');
    callbacks.setHighContrast(on).then((j) => {
      if (!j || !j.ok) {
        hcChk.checked = !on;
        say((j && j.detail) || 'Could not change high contrast.', 'err');
        return;
      }
      st.themes = j.themes || st.themes;
      callbacks.applyThemePayload(j, st.mode === 'engine');
      updateCommitted();
      updateValidation();
      say('High contrast ' + (on ? 'on' : 'off') + ' \u2014 WCAG AAA for every theme.', 'ok');
    });
  });
  const hcRow = h('label', { class: 'chk theme-hc', title: 'WCAG AAA contrast for any theme (GUI and TUI)' },
    hcChk, ' ', callbacks.hcLabel);

  const workbench = h('div', { class: 'theme-workbench' },
    h('div', { class: 'theme-col' },
      h('div', { class: 'theme-hint', text: 'Active palette \u2014 ten shared tokens' }),
      editor),
    h('div', { class: 'theme-col' },
      h('div', { class: 'theme-hint', text: tFn('gui.theme.preview_title', null, 'Live sample preview') }),
      previewCard,
      valBox));

  const content = h('div', {},
    h('div', {
      class: 'theme-hint',
      text: 'GUI schemes paint their full crafted palette and save as gui_theme. '
        + 'Presets and custom palettes are shared with the terminal TUI. '
        + 'Edit any of the ten colors for a live preview.',
    }),
    hcRow,
    grid,
    workbench,
    h('div', { class: 'theme-actions' }, nameInp, saveBtn, delBtn),
    status,
    h('div', { class: 'theme-hint', text: 'Import / Paste JSON' }),
    importBox,
    h('div', { class: 'theme-actions' }, importBtn, exportBtn, loadPriorNordBtn));

  const cancelLabel = tFn('common.cancel', null, 'Cancel');
  const closeLabel = tFn('common.close', null, 'Close');
  PDC.modal('Theme Manager & Custom Color Editor', content, [
    { label: cancelLabel, noPersona: true, onclick: (close) => {
      restoreOpened().then(() => { try { close(); } catch (e) {} });
      return false;
    } },
    { label: closeLabel, noPersona: true },
  ], {
    wide: true,
    onClose: () => {
      if (st.hasDraft) restoreCommitted();
      callbacks.loadActiveTheme();
    },
  });
  syncInputs(st.draft);
  callbacks.renderGrid(grid);
  if (!st.builtin.has(st.selected)) nameInp.value = st.selected;
  delBtn.disabled = st.builtin.has(st.selected);
  return {
    grid, nameInp, delBtn, say, syncInputs, clear,
    updateValidation, updateCommitted, restoreCommitted,
  };
}

function focusThemePill(grid, name) {
  if (!grid || !name) return;
  const pills = grid.querySelectorAll('.theme-pill');
  for (let i = 0; i < pills.length; i += 1) {
    if (pills[i].title === name) {
      try { pills[i].focus({ preventScroll: true }); }
      catch (e) { try { pills[i].focus(); } catch (e2) {} }
      return;
    }
  }
}

function showThemeConflictDialog(j, sentRevision, onReload) {
  const expected = (j && j.expected_revision) || sentRevision || '';
  const current = (j && j.current_revision) || '';
  const revNote = (expected || current)
    ? ' (' + (expected ? expected.slice(0, 8) : '?') + ' \u2192 ' + (current ? current.slice(0, 8) : '?') + ')'
    : '';
  const detail = (j && j.detail) || PDC.t('settings.conflict.detail', null,
    'The config file changed since you loaded it. Reload before saving.');
  const body = h('div', { id: 'settingsConflictDialog' },
    h('p', { id: 'settingsConflictDetail', style: 'white-space:pre-wrap;margin:0 0 8px',
      text: detail + revNote }),
    h('p', { class: 'muted small-text', style: 'margin:0',
      text: PDC.t('settings.conflict.hint', null,
        'Another window or tab saved a newer config. Reload to get the latest values, then reapply your edit.') }));
  PDC.modal(PDC.t('settings.conflict.title', null, 'Settings conflict'), body, [
    { label: PDC.t('settings.conflict.reload', null, 'Reload'), primary: true, noPersona: true,
      onclick: () => { if (onReload) onReload(); } },
  ], { narrow: true });
}

export {
  PRIOR_NORD_CATPPUCCIN,
  THEME_CSS_KEYS,
  THEME_FIELDS,
  THEME_TOKEN_KEYS,
  applyThemeTokens,
  auditThemeDraft,
  buildThemeManagerUI,
  clearThemeTokens,
  contrastRatio,
  expandThemeHex,
  focusThemePill,
  openThemeManagerModal,
  relativeLuminance,
  restoreThemeSnapshot,
  showThemeConflictDialog,
  snapshotThemeState,
  themeContrast,
  themeCssProperties,
  toHighContrast,
};
