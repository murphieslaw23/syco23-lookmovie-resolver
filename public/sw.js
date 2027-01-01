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
  '/assets/explore-hub.js',
  '/assets/dependency-loader.js'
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

// WebTorrent file server. The protocol matches webtorrent's worker-server
// (MIT License, WebTorrent LLC <https://webtorrent.io/opensource>): the page
// streams torrent chunks over a MessageChannel and the worker answers range
// requests from the video element, so torrent playback needs no server.
let torrentCancellable = false;

async function serveTorrentRequest(request) {
  const url = request.url;
  // A new file request starts a fresh playback, so allow stall timers again.
  if (!url.includes('/webtorrent/cancel/')) torrentCancellable = false;
  const scope = self.registration.scope;
  if (!url.startsWith(scope + 'webtorrent/')) return new Response('', { status: 404 });
  if (url.startsWith(scope + 'webtorrent/keepalive/')) return new Response();
  if (url.startsWith(scope + 'webtorrent/cancel/')) {
    return new Response(new ReadableStream({ cancel() { torrentCancellable = true; } }));
  }
  const { method, headers, destination } = request;
  const clientList = await clients.matchAll({ type: 'window', includeUncontrolled: true });
  if (!clientList.length) return new Response('', { status: 503 });
  const channels = [];
  const [data, port] = await new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      for (const channel of channels) {
        if (channel.port1 !== value[1]) channel.port1.close();
      }
      resolve(value);
    };
    timer = setTimeout(() => finish([{ body: '', status: 504 }, null]), 15000);
    for (const client of clientList) {
      const channel = new MessageChannel();
      channels.push(channel);
      channel.port1.onmessage = ({ data }) => finish([data, channel.port1]);
      client.postMessage({
        url, method, headers: Object.fromEntries(headers.entries()), scope, destination, type: 'webtorrent'
      }, [channel.port2]);
    }
  });
  if (!port || (data.body !== 'STREAM' && data.body !== 'DOWNLOAD')) {
    return new Response(data.body || '', { status: data.status || 404, headers: data.headers || {} });
  }
  let stallTimer = null;
  return new Response(new ReadableStream({
    pull(controller) {
      return new Promise((resolve) => {
        port.onmessage = ({ data: chunk }) => {
          if (chunk) controller.enqueue(chunk);
          else {
            clearTimeout(stallTimer);
            try { controller.close(); } catch (e) {}
            port.onmessage = null;
          }
          resolve();
        };
        if (!torrentCancellable) {
          clearTimeout(stallTimer);
          if (data.body === 'STREAM') {
            stallTimer = setTimeout(() => {
              try { controller.close(); } catch (e) {}
              port.postMessage(false);
              port.onmessage = null;
              resolve();
            }, 5000);
          }
        }
        port.postMessage(true);
      });
    },
    cancel() {
      port.postMessage(false);
      clearTimeout(stallTimer);
      port.onmessage = null;
    }
  }), { status: data.status || 200, statusText: data.statusText, headers: data.headers || {} });
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Torrent playback: WebTorrent asks the page for file chunks via this worker.
  if (url.pathname.startsWith('/webtorrent/')) {
    event.respondWith(serveTorrentRequest(request).catch(() => new Response('', { status: 503 })));
    return;
  }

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
