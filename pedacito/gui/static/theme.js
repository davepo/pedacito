// Applied before first paint so a saved theme/layout does not flash.
// The scheme marker (localStorage pedacito_theme) is either one of the eleven
// CSS-native gui_theme schemes -- painted by its crafted themes.css block via
// the data-theme attribute -- or an engine palette name (a themes.json
// custom palette), painted by the cached derived inline properties. A
// CSS-native marker, or the server-injected gui_theme attribute when no
// marker exists, must never be overpainted by a stale engine cache.
(function () {
  var CSS_SCHEMES = ['slate', 'light', 'daylight', 'nord', 'midnight',
    'jazz_solo', 'trapper_keeper', 'memphis_arcade', 'windbreaker',
    'high_contrast_dark', 'high_contrast_light'];
  var LANGS = ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh'];
  function srgbChannel(byteVal) {
    var c = byteVal / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }
  function relativeLuminance(hex) {
    var raw = String(hex || '').trim().replace('#', '');
    if (raw.length === 3) {
      raw = raw[0] + raw[0] + raw[1] + raw[1] + raw[2] + raw[2];
    }
    if (!/^[0-9a-f]{6}$/i.test(raw)) return 0;
    return 0.2126 * srgbChannel(parseInt(raw.slice(0, 2), 16))
      + 0.7152 * srgbChannel(parseInt(raw.slice(2, 4), 16))
      + 0.0722 * srgbChannel(parseInt(raw.slice(4, 6), 16));
  }
  try {
    var t = localStorage.getItem('pedacito_theme');
    var attr = document.documentElement.getAttribute('data-theme');
    var cssNative = t && CSS_SCHEMES.indexOf(t) >= 0;
    var serverCss = !t && attr && CSS_SCHEMES.indexOf(attr) >= 0;
    if (cssNative) {
      if (t === 'slate') document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', t);
    } else if (t) {
      // Engine palette: the inline cache below paints it, no CSS block.
      document.documentElement.removeAttribute('data-theme');
    }
    var r = document.documentElement.style;
    if (!cssNative && !serverCss) {
      // Unified theme engine: the last applied persisted palette is cached as
      // fully resolved CSS properties, so a reload paints in the user's colors
      // before /api/themes answers. Live drafts are never written here.
      var cached = JSON.parse(localStorage.getItem('pedacito_theme_css') || '{}');
      Object.keys(cached).forEach(function (k) {
        if (typeof cached[k] === 'string' && cached[k]) r.setProperty(k, cached[k]);
      });
      var bgHex = String(cached['--bg'] || '');
      if (bgHex) {
        var lum = relativeLuminance(bgHex);
        var sch = lum >= 0.179 ? 'light' : 'dark';
        r.colorScheme = sch;
        document.documentElement.dataset.scheme = sch;
      }
    } else {
      document.documentElement.removeAttribute('data-scheme');
    }
    var lang = localStorage.getItem('pedacito_lang');
    if (LANGS.indexOf(lang) >= 0) {
      document.documentElement.lang = lang;
    }
    var w = JSON.parse(localStorage.getItem('pedacito_layout') || '{}');
    if (w.left) r.setProperty('--left', w.left + 'px');
    if (w.right) r.setProperty('--right', w.right + 'px');
    if (w.term) r.setProperty('--term-h', w.term + 'px');
    var ch = parseInt(localStorage.getItem('pedacito_composer_height') || '0', 10);
    if (ch) r.setProperty('--composer-h', Math.max(64, ch) + 'px');
  } catch (e) {}
})();
