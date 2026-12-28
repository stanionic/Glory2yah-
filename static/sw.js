// ═══════════════════════════════════════════════════════════════
// Glory2YahPub Service Worker v5.0 — OFFLINE-FIRST
// Progressive Web App — offline app shell + module pages + data cache
//
// Registered from static/js/install.js as `/sw.js` (root scope), so it can
// control the whole site. Served by the `/sw.js` route in app/routes/main.py
// with `Cache-Control: no-cache` so a new version is picked up on next load.
//
// Companion client layer: static/js/g2y-offline.js (injected on every HTML
// page). It keeps an IndexedDB queue of mutations made offline, replays them
// when the network returns, and refreshes the page with fresh server data.
//
// Rules of the house:
//   • GET only, same-origin only (known CDNs cache-first too). Mutations are
//     left to g2y-offline.js so they can be queued and replayed idempotently.
//   • NEVER touch /socket.io/ (caching the polling transport breaks live
//     video conferences and real-time notifications).
//   • NEVER cache auth/admin responses, anything marked `no-store` / `private`
//     or carrying Set-Cookie.
//   • Pages of every module are cached network-first (fresh when online, last
//     known copy offline). API GET responses are cached network-first so each
//     module shows real data offline and updates when the internet returns.
//   • Login/logout wipes the private page/API caches (shared-device safety).
// ═══════════════════════════════════════════════════════════════

const CACHE_VERSION = 'glory2yahpub-v5';
const STATIC_CACHE = `${CACHE_VERSION}-static`;
const DYNAMIC_CACHE = `${CACHE_VERSION}-dynamic`;
const IMAGE_CACHE = `${CACHE_VERSION}-images`;
const API_CACHE = `${CACHE_VERSION}-api`;
const OFFLINE_URL = '/pwa/offline';

// ───── App shell pre-cached on install ─────
// Versioned JS/CSS URLs must match the <script>/<link> tags in templates so a
// new deploy is fetched immediately even by clients still controlled by an
// older service worker (which cached the unversioned URL).
const PRECACHE_URLS = [
  OFFLINE_URL,
  '/manifest.json',
  '/static/css/style.css',
  '/static/css/pwa.css',
  '/static/css/g2y-app.css',
  '/static/css/variables.css',
  '/static/css/components.css',
  '/static/js/install.js',
  '/static/js/install.js?v=5',
  '/static/js/g2y-app.js',
  '/static/js/script.js',
  '/static/js/g2y-offline.js?v=4',
  '/static/js/socket.io.min.js',
  '/static/images/logo.png',
  '/static/images/pwa-icons/icon-192.png',
  '/static/images/pwa-icons/icon-512.png'
];

// Surfaces the SW must stay completely out of (realtime, auth, back-office).
const NEVER_PATHS = [
  '/socket.io',
  '/auth',
  '/admin',
  '/callmebot'
];

// Private or non-idempotent responses that are never stored for offline use.
const NO_STORE_PREFIXES = [
  '/auth/',
  '/admin',
  '/pwa/api/analytics',
  '/pwa/api/events'
];

function matchesPrefix(pathname, prefixes) {
  return prefixes.some(p => pathname === p || pathname.startsWith(p + '/') || pathname.startsWith(p + '?'));
}

function isNeverCached(pathname) {
  return matchesPrefix(pathname, NEVER_PATHS) || matchesPrefix(pathname, NO_STORE_PREFIXES);
}

function isNavigationCacheable(pathname) {
  return !isNeverCached(pathname);
}

// JSON/data endpoints of the modules (GET only).
function isApiGet(request, url) {
  if (url.pathname.includes('/api/') || /\/api\/?$/.test(url.pathname)) return true;
  const accept = request.headers.get('Accept') || '';
  return accept.includes('application/json');
}

// ───── INSTALL ─────
self.addEventListener('install', event => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(STATIC_CACHE)
      .then(cache => Promise.all(PRECACHE_URLS.map(u =>
        // One failing asset must not abort the whole install.
        cache.add(new Request(u, { cache: 'reload' })).catch(err =>
          console.warn('[SW] pre-cache skipped:', u, err && err.message))
      )))
      .then(() => console.log('[SW] pre-cached app shell v5'))
  );
});

// ───── ACTIVATE: drop caches from older versions ─────
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(names => Promise.all(
      names
        .filter(n => n.startsWith('glory2yahpub-') && !n.startsWith(CACHE_VERSION))
        .map(n => {
          console.log('[SW] deleting old cache:', n);
          return caches.delete(n);
        })
    )).then(() => self.clients.claim())
      .then(() => self.clients.matchAll({ type: 'window' }).then(clients =>
        clients.forEach(c => c.postMessage({ type: 'G2Y_SW_ACTIVATED', version: CACHE_VERSION }))
      ))
  );
});

async function clearPrivateCaches() {
  try {
    await Promise.all([caches.delete(DYNAMIC_CACHE), caches.delete(API_CACHE)]);
  } catch (e) { /* ignore */ }
}

// ───── FETCH ─────
self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  const sameOrigin = url.origin === self.location.origin;

  // Mutations are handled by g2y-offline.js (queue + idempotent replay).
  if (request.method !== 'GET') return;
  if (isNeverCached(url.pathname)) {
    if (url.pathname.startsWith('/auth/logout')) {
      event.respondWith(fetch(request).then(resp => { clearPrivateCaches(); return resp; })
        .catch(() => offlineFallback(request)));
    }
    return;
  }
  if (!sameOrigin) {
    // Only the known CDNs are cached; anything else goes straight to network.
    if (!/cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com/.test(url.hostname)) return;
    event.respondWith(cacheFirstWithRefresh(request, STATIC_CACHE));
    return;
  }

  // Static assets: images are cache-first-ish (stale-while-revalidate).
  // Scripts/CSS are network-first so a deploy takes effect on the very next
  // page load instead of serving a stale cached handler; the cached copy is
  // still used offline, so the app keeps working without internet.
  if (url.pathname.startsWith('/static/')) {
    const isImage = url.pathname.startsWith('/static/images/') || url.pathname.startsWith('/static/uploads/');
    if (isImage) {
      event.respondWith(staleWhileRevalidate(request, IMAGE_CACHE));
    } else {
      event.respondWith(networkFirstWithCache(request, STATIC_CACHE, true));
    }
    return;
  }

  // PWA API (settings/analytics/stats): network-first, never breaks offline.
  if (url.pathname.startsWith('/pwa/api/')) {
    event.respondWith(networkFirstWithCache(request, API_CACHE, url.pathname.startsWith('/pwa/api/settings')));
    return;
  }

  // Module data APIs (marketplace, konferans, wifi, cart, …): network-first
  // with cached copy offline — fresh data updates the cache when online.
  if (isApiGet(request, url)) {
    event.respondWith(networkFirstWithCache(request, API_CACHE, true));
    return;
  }

  // Page navigations: network-first, cached last-known page offline, then the
  // offline page as last resort.
  if (request.mode === 'navigate') {
    event.respondWith(
      networkFirstWithCache(request, DYNAMIC_CACHE, isNavigationCacheable(url.pathname))
    );
    return;
  }

  // Other same-origin GETs (XHR/fetch of pages, exports…): network-first with
  // cached fallback, never storing blindly.
  event.respondWith(networkFirstWithCache(request, DYNAMIC_CACHE, false));
});

// ───── STRATEGIES ─────

/**
 * Serve the cached copy immediately (if any) and refresh the cache in background.
 */
async function staleWhileRevalidate(request, cacheName) {
  const cache = await caches.open(cacheName);
  const cached = await cache.match(request);
  const network = fetch(request).then(response => {
    if (isCacheable(response)) cache.put(request, response.clone());
    return response;
  }).catch(() => null);
  return cached || (await network) || offlineFallback(request);
}

/** Cache-first, but a miss is fetched and stored (used for CDN/pre-cached shell). */
async function cacheFirstWithRefresh(request, cacheName) {
  const cache = await caches.open(cacheName);
  const cached = await cache.match(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    if (isCacheable(response)) cache.put(request, response.clone());
    return response;
  } catch (err) {
    return offlineFallback(request);
  }
}

/**
 * Network-first; falls back to the cached copy when offline OR when the
 * network/proxy answers with a gateway error (502/503/504). Treating those
 * 5xx gateway responses as "network unavailable" is what lets a cached module
 * page open on flaky connections and captive portals, not only when fetch()
 * rejects. Fresh 200 responses keep updating the cache so modules refresh as
 * soon as the internet is back.
 */
async function networkFirstWithCache(request, cacheName, allowStore) {
  const cache = await caches.open(cacheName);
  let response = null;
  try {
    response = await fetch(request);
  } catch (err) {
    response = null;
  }
  const gatewayDown = response && [502, 503, 504].includes(response.status);
  if (response && !gatewayDown) {
    if (allowStore && isCacheable(response)) {
      cache.put(request, response.clone()).catch(() => {});
    }
    return response;
  }
  // Offline or gateway error: look for the last known copy.
  let cached = await cache.match(request);
  if (!cached) cached = await cache.match(request, { ignoreSearch: true });
  if (cached) return cached;
  return offlineFallback(request);
}

function inlineOfflinePage() {
  return new Response(
    '<!DOCTYPE html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<title>Offline — Glory2YahPub</title><style>body{font-family:system-ui,sans-serif;background:#002366;color:#fff;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px}' +
    '.b{max-width:420px;text-align:center}h1{color:#FFD700}a{display:block;margin:10px 0;padding:12px;border-radius:12px;background:rgba(255,255,255,.12);color:#fff;text-decoration:none;font-weight:700}</style></head><body><div class="b">' +
    '<h1>Ou offline</h1><p>Paj sa a poko sove sou aparèy la. Men paj ou ka louvri offline:</p>' +
    '<a href="/">Akèy</a><a href="/mache">Mache (Marketplace)</a><a href="/konferans/">Konferans</a><a href="/wifi/">WiFi Zone</a><a href="/cart/">Panyen</a>' +
    '</div></body></html>',
    { status: 200, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
  );
}

async function offlineFallback(request) {
  if (request.mode === 'navigate') {
    const offline = await caches.match(OFFLINE_URL);
    if (offline) return offline;
    return inlineOfflinePage();
  }
  return new Response('Offline', {
    status: 503,
    headers: { 'Content-Type': 'text/plain; charset=utf-8', 'X-G2Y-Offline': '1' }
  });
}

/** Only 200, same-origin-ish, non-streamed, non-private responses may be stored. */
function isCacheable(response) {
  if (!response || response.status !== 200 || response.type === 'opaque') return false;
  if (response.headers.get('Set-Cookie')) return false;
  const cc = (response.headers.get('Cache-Control') || '').toLowerCase();
  if (cc.includes('no-store') || cc.includes('private')) return false;
  return true;
}

// ───── BACKGROUND SYNC (wakes the page's g2y-offline.js queue replay) ─────
self.addEventListener('sync', event => {
  if (event.tag === 'g2y-offline-sync') {
    event.waitUntil(
      self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clients => {
        clients.forEach(c => c.postMessage({ type: 'G2Y_SYNC_OFFLINE' }));
      })
    );
  }
});

// ───── MESSAGES (from install.js / g2y-offline.js) ─────
self.addEventListener('message', event => {
  if (!event.data) return;
  if (event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
  if (event.data.type === 'CLEAR_CACHE') {
    caches.keys().then(names => Promise.all(names.map(n => caches.delete(n))))
      .then(() => event.ports[0] && event.ports[0].postMessage({ success: true }));
  }
  if (event.data.type === 'CLEAR_PRIVATE_CACHE') {
    event.waitUntil(clearPrivateCaches());
  }
  if (event.data.type === 'G2Y_PING') {
    event.source && event.source.postMessage({ type: 'G2Y_PONG', version: CACHE_VERSION });
  }
});
