// Agent-Bridge /app/ service worker (unified-ui step 5)
// Offline worker for /app/ shell only. Classic UI uses /sw.js (bridge-v27).

const CACHE_NAME = 'bridge-app-v2'; // v2: YOM brand icons (icons are cache-first)
const CACHE_PREFIX = 'bridge-app-';

const PRECACHE = [
  '/static/app/index.html',
  '/static/app/manifest.json',
  '/static/app/icon-192.png',
  '/static/app/icon-512.png',
  '/static/app/notices.css',
  '/static/app/telemetry.css',
  '/static/working-bubble.css',
  '/static/app/errors.js',
  '/static/app/main.js',
  '/static/app/api.js',
  '/static/app/md.js',
  '/static/app/working-bubble.js',
  '/static/app/telemetry.js',
  '/static/app/boot.js',
  '/static/app/schemes.css',
  '/static/app/yom-ds.css',
  '/static/app/yom-themes/kit/schemes.css',
  '/static/app/yom-themes/kit/yom-ds.css',
  '/static/app/yom-themes/kit/app.css',
  '/static/app/yom-themes/kit/catalogue.css',
  '/static/app/yom-themes/kit/boot.js',
  '/static/app/yom-themes/kit/appearance.js',
  '/static/app/yom-themes/kit/appearance.global.js',
  '/static/app/yom-themes/kit/icons.svg',
  '/static/app/yom-themes/kit/grain.png',
  '/static/app/yom-themes/themes-index.json',
  '/static/app/yom-themes/yom-themes.json',
  '/static/app/yom-themes/themes/classic/theme.json',
  '/static/app/yom-themes/themes/classic/preview.png',
  '/static/app/yom-themes/themes/_fixtures/every-variant/theme.json',
  '/static/app/yom-themes/themes/_fixtures/every-variant/theme.css',
  '/static/app/yom-themes/themes/_fixtures/every-variant/icons.svg',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE_NAME);
      await cache.addAll(PRECACHE);
      try {
        const res = await fetch('/app/', { credentials: 'same-origin' });
        if (res.ok) {
          const clone = res.clone();
          const text = await clone.text();
          if (text.includes('id="app"') || text.includes('data-view="list"')) {
            await cache.put(
              '/app/',
              new Response(text, {
                headers: res.headers,
                status: res.status,
                statusText: res.statusText,
              })
            );
          }
        }
      } catch (e) {
        /* best-effort live fetch */
      }
      if (!(await cache.match('/app/'))) {
        const shell = await cache.match('/static/app/index.html');
        if (shell) {
          await cache.put('/app/', shell.clone());
        }
      }
      await self.skipWaiting();
    })()
  );
});

// Activate: clean up older app caches only.
// Preserves classic caches like bridge-v27 and other prefixes.
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((names) =>
      Promise.all(
        names
          .filter((n) => n.startsWith(CACHE_PREFIX) && n !== CACHE_NAME)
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

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  // Never cache or intercept API calls. Straight to network.
  // Never serve a stale authenticated response.
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname === '/pair' ||
    url.pathname === '/auth'
  ) {
    return;
  }

  // Navigations: network-first, fall back to cached /app/ shell.
  if (event.request.mode === 'navigate') {
    if (url.pathname.startsWith('/app') || url.pathname === '/app') {
      event.respondWith(
        fetch(event.request)
          .then((response) => {
            if (response.ok) {
              const clone = response.clone();
              clone
                .text()
                .then((text) => {
                  if (
                    text.includes('id="app"') ||
                    text.includes('data-view="list"')
                  ) {
                    caches.open(CACHE_NAME).then((cache) =>
                      cache.put(
                        '/app/',
                        new Response(text, {
                          headers: response.headers,
                          status: response.status,
                          statusText: response.statusText,
                        })
                      )
                    );
                  }
                })
                .catch(() => {});
            }
            return response;
          })
          .catch(async () => {
            const cached = await caches.match(event.request);
            if (cached) return cached;
            const shell = await caches.match('/app/');
            if (shell) return shell;
            return caches.match('/static/app/index.html');
          })
      );
      return;
    }
  }

  // Static assets under /static/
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
          .catch(() => caches.match(event.request, { ignoreSearch: true }))
      );
      return;
    }

    event.respondWith(
      caches.match(event.request, { ignoreSearch: true }).then((cached) => {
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
