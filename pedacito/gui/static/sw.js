/* Pedacito offline-shell service worker (WP-5204).
 *
 * Caches ONLY the static UI shell so the mobile PWA loads offline. It never
 * touches /api/* (diffs, transcripts, logs, tokens), /preview/* (project files)
 * or the /events stream: those are sensitive and volatile, and must always
 * come from the network.
 */
const PED_VERSION = '0.9.10';
const CACHE_PREFIX = 'pedacito-shell-';
const CACHE = `${CACHE_PREFIX}${PED_VERSION}`;
const SHELL = [
  '/',
  '/index.html',
  '/app.css',
  '/static/app.css',
  '/styles/components.css',
  '/styles/themes.css',
  '/styles/workspace.css',
  '/static/styles/components.css',
  '/static/styles/themes.css',
  '/static/styles/workspace.css',
  '/app.js',
  '/static/app.js',
  '/settings.js',
  '/static/settings.js',
  '/theme.js',
  '/static/theme.js',
  '/vendor.js',
  '/static/vendor.js',
  '/manifest.webmanifest',
  '/static/icons/pedacito.svg',
  '/static/icons/pedacito.png',
  '/views/agents.js',
  '/views/artifacts.js',
  '/views/benchmarks.js',
  '/views/campaign.js',
  '/views/chat.js',
  '/views/controls.js',
  '/views/cutover.js',
  '/views/dialogs.js',
  '/views/diagnostics.js',
  '/views/file_viewer.js',
  '/views/help.js',
  '/views/index_scope.js',
  '/views/markdown.js',
  '/views/mobile.js',
  '/views/palette.js',
  '/views/permission.js',
  '/views/plan.js',
  '/views/review.js',
  '/views/runner_drawer.js',
  '/views/security.js',
  '/views/sessions.js',
  '/views/settings_bench_cost.js',
  '/views/settings_essential.js',
  '/views/settings_mcp.js',
  '/views/settings_extensions.js',
  '/views/settings_policy.js',
  '/views/settings_providers.js',
  '/views/themes.js',
  '/views/trace.js',
  '/views/visual_debug.js',
  '/views/workspace.js',
  '/views/usage.js',
  '/static/views/agents.js',
  '/static/views/artifacts.js',
  '/static/views/benchmarks.js',
  '/static/views/campaign.js',
  '/static/views/chat.js',
  '/static/views/controls.js',
  '/static/views/cutover.js',
  '/static/views/dialogs.js',
  '/static/views/diagnostics.js',
  '/static/views/file_viewer.js',
  '/static/views/help.js',
  '/static/views/index_scope.js',
  '/static/views/markdown.js',
  '/static/views/mobile.js',
  '/static/views/palette.js',
  '/static/views/permission.js',
  '/static/views/plan.js',
  '/static/views/review.js',
  '/static/views/runner_drawer.js',
  '/static/views/security.js',
  '/static/views/sessions.js',
  '/static/views/settings_bench_cost.js',
  '/static/views/settings_essential.js',
  '/static/views/settings_mcp.js',
  '/static/views/settings_extensions.js',
  '/static/views/settings_policy.js',
  '/static/views/settings_providers.js',
  '/static/views/themes.js',
  '/static/views/trace.js',
  '/static/views/visual_debug.js',
  '/static/views/workspace.js',
  '/static/views/usage.js',
];

// Populate the shell cache incrementally (two attempts per entry) so one
// failing fetch can never leave the whole cache empty the way a single
// atomic addAll() rejection did.
async function precacheShell() {
  const cache = await caches.open(CACHE);
  let pending = SHELL.slice();
  for (let attempt = 0; attempt < 2 && pending.length; attempt += 1) {
    const failed = [];
    await Promise.all(pending.map(async (path) => {
      try {
        const response = await fetch(path, { cache: 'reload' });
        if (!response || !response.ok) throw new Error('HTTP ' + (response ? response.status : 'error'));
        await cache.put(path, response);
      } catch (_err) {
        failed.push(path);
      }
    }));
    pending = failed;
  }
}

self.addEventListener('install', (event) => {
  event.waitUntil(precacheShell().catch(() => {}));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((k) => k.startsWith(CACHE_PREFIX) && k !== CACHE)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  // Never serve a cached copy of sensitive/API data.
  if (url.pathname.startsWith('/api/') ||
      url.pathname.startsWith('/preview/') ||
      url.pathname === '/events' ||
      url.pathname.startsWith('/api/events')) {
    return;
  }
  // Only same-origin shell requests with no query string may touch Cache
  // Storage. A cross-origin request must not be served from (or written to)
  // the shell cache, and a query like `/?pair=<code>` must never persist the
  // one-time pairing code to Cache Storage.
  if (url.origin !== self.location.origin || url.search) {
    return;
  }
  // Network-first for HTML navigation and static JS/CSS so upgrades take
  // effect immediately without stranding users on stale cached shell assets.
  const isScriptOrStyle = url.pathname.endsWith('.js') || url.pathname.endsWith('.css');
  if (url.pathname === '/' || url.pathname === '/index.html' || isScriptOrStyle) {
    event.respondWith(
      fetch(req).then((response) => {
        if (response && response.ok && SHELL.includes(url.pathname)) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return response;
      }).catch(() => caches.open(CACHE).then((cache) => cache.match(req)))
    );
    return;
  }
  event.respondWith(
    caches.open(CACHE).then((cache) =>
      cache.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((response) => {
          if (response && response.ok && SHELL.includes(url.pathname)) {
            const copy = response.clone();
            cache.put(req, copy).catch(() => {});
          }
          return response;
        });
      })
    )
  );
});
