// Agent-Bridge service worker (BL-033)
// Caches static assets for faster repeat loads. Chat data is always fetched
// live — the service worker only caches the shell (HTML, CSS, JS, icons).

// Bump on every static-asset / strategy change.
// bridge-v13: do not let start_url cache failure abort SW install
// (cache.addAll is all-or-nothing; a no-store "/" would block Android install).
// bridge-v14: never cache the manifest. v13 precached
// /static/manifest.webmanifest and served it cache-first, so a phone that
// installed v13 kept answering manifest reads from its own cache and never
// saw the absolute-URL manifest Caddy started serving afterwards. The
// manifest is the one document Chrome must always re-read from the origin.
// bridge-v15: CLD 2026-09-29 phone-GUI fixes (D2/D4/D5 poll races, Stop
// button restored to its small outlined design) — bust the cached CSS/JS.
// bridge-v16: D10 helper-model suffix on bubble usage meta.
// bridge-v17: R2 phone preview — smaller solid stop icon, stable stopped
// bubble width (gallery accept change reverted in 08f1dcc).
// bridge-v18: Edit-prompt pencil after Stop attaches to the last user bubble.
// bridge-v19: Stop stays a compact pill after confirm (stop-requesting).
// bridge-v20: user-bubble markdown contrast, table wrap, copy hit area,
// side-rail 1px overflow.
// bridge-v21: Stop is a real svg icon + text label, no pseudo-element painting.
// bridge-v22: Stop rebuilt like Send (plain button, text glyph).
// bridge-v24: page re-asserts Stop over the APK's injected solid-red CSS.
// bridge-v25: the shared UI's kit moved into the pinned bundle under
// /static/app/yom-themes/ and the loose kit files were deleted; activating v25
// drops the caches that still hold them.
// bridge-v26: classic screens share theme/scheme/font/density + per-machine
// override + Open new UI entry with /app/ (BL-186 step 5).
// bridge-v27: YOM brand icons replace the placeholder icons. Icons are
// cache-first, so activating v27 drops the caches that hold the old ones.
const CACHE_NAME = 'bridge-v27';
const MANIFEST_PATH = '/static/manifest.webmanifest';
const PRECACHE = [
  '/static/htmx.min.js',
  '/static/icon-192.png',
  '/static/icon-512.png',
  '/static/icon.svg',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE_NAME);
      await cache.addAll(PRECACHE);
      try {
        const res = await fetch('/', { credentials: 'same-origin' });
        if (res.ok) await cache.put('/', res.clone());
      } catch (e) {
        /* start_url cache is best-effort; SW must still activate */
      }
      await self.skipWaiting();
    })()
  );
});

// Activate: clean up old caches (bridge-v1…v7, etc.)
// Preserves classic CACHE_NAME as well as unified UI app caches (bridge-app-*).
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((names) =>
      Promise.all(
        names
          .filter((n) => n !== CACHE_NAME && !n.startsWith('bridge-app-'))
          .map((n) => caches.delete(n))
      )
    )
  );
  self.clients.claim();
});

function isCssOrJs(pathname) {
  return (
    pathname.endsWith('.css') ||
    pathname.endsWith('.js') ||
    pathname.endsWith('.mjs')
  );
}

// Fetch:
// - navigations (start_url): network-first, fall back to cached "/"
// - CSS/JS: network-first, fall back to cache
// - the manifest: never intercepted, always straight to the network
// - other /static/*: cache-first (icons)
// - everything else (API, HTMX polls): network, still via respondWith so
//   Chrome Android sees a fetch handler that covers the origin
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  // bridge-v14: leave the manifest entirely to the browser. Chrome's
  // installability check must see the live origin response, not a cached
  // copy from whenever this worker was first installed.
  if (url.pathname === MANIFEST_PATH) {
    return;
  }

  if (event.request.mode === 'navigate') {
    event.respondWith(
      fetch(event.request)
        .then((response) => {
          if (response.ok && (url.pathname === '/' || url.pathname === '')) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put('/', clone));
          }
          return response;
        })
        .catch(() => caches.match('/'))
    );
    return;
  }

  if (url.pathname.startsWith('/static/')) {
    if (isCssOrJs(url.pathname)) {
      event.respondWith(
        fetch(event.request)
          .then((response) => {
            if (response.ok) {
              const clone = response.clone();
              caches.open(CACHE_NAME).then((cache) =>
                cache.put(event.request, clone)
              );
            }
            return response;
          })
          .catch(() => caches.match(event.request))
      );
      return;
    }

    event.respondWith(
      caches.match(event.request).then((cached) => {
        if (cached) return cached;
        return fetch(event.request).then((response) => {
          if (response.ok) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) =>
              cache.put(event.request, clone)
            );
          }
          return response;
        });
      })
    );
    return;
  }

  event.respondWith(fetch(event.request));
});
