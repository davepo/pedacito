/* Pedacito offline-shell service worker (WP-5204).
 *
 * Caches ONLY the static UI shell so the mobile PWA loads offline. It never
 * touches /api/* (diffs, transcripts, logs, tokens), /preview/* (project files)
 * or the /events stream: those are sensitive and volatile, and must always
 * come from the network.
 */
const CACHE = 'pedacito-shell-v1';
const SHELL = [
  '/',
  '/index.html',
  '/app.css',
  '/app.js',
  '/settings.js',
  '/theme.js',
  '/vendor.js',
  '/manifest.webmanifest',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(SHELL)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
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
  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) return cached;
      return fetch(req).then((response) => {
        if (response && response.ok && SHELL.includes(url.pathname)) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return response;
      });
    })
  );
});
