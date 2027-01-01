const CACHE_PREFIX = 'cinewire-shell-';
const CACHE_NAME = CACHE_PREFIX + 'v5';
const APP_SHELL = [
  '/',
  '/manifest.webmanifest',
  '/assets/cinewire-pwa-icon.svg',
  '/assets/cinewire-mark.svg',
  '/assets/cinewire-icons.svg',
  '/assets/rail-controller.js',
  '/assets/rail-loaders.js',
  '/assets/explore-hub.js'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys
        .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME)
        .map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Resolver, TMDB, token and stream responses must always remain network-only.
  if (url.pathname.startsWith('/api/') ||
      url.pathname.startsWith('/resolve/') ||
      url.pathname.startsWith('/stream/')) return;

  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put('/', copy));
        }
        return response;
      }).catch(async () => {
        const cached = await caches.match('/');
        if (cached) return cached;
        return new Response('CINEWIRE is offline. Reconnect and try again.', {
          status: 503,
          headers: { 'Content-Type': 'text/plain; charset=utf-8' }
        });
      })
    );
    return;
  }

  // Cache-first only for same-origin static shell assets.
  if (APP_SHELL.includes(url.pathname) ||
      /\.(?:css|js|svg|png|webp|woff2?)$/i.test(url.pathname)) {
    event.respondWith(
      caches.match(request).then((cached) => cached || fetch(request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
        }
        return response;
      }))
    );
  }
});
