/* sw.js — the app shell only.

 * Deliberately does NOT cache any API response. Contract §1 says `Cache-Control: no-store`
 * precisely so a stale queue cannot survive a re-import, and a service worker that cached
 * /inbox would defeat that from the client side. Offline you get the shell, the honesty
 * framework, and an explicit "the API did not answer" panel — never a replayed old queue.
 *
 * Shell assets are NETWORK-FIRST, cache only as the offline fallback. The first version
 * was cache-first with a fixed cache key, which had two consequences on this box:
 *   1. A CSS/JS edit could never reach an already-installed PWA. That is not theoretical:
 *      on 2026-11-05 the brief-card wrap fix and the surface-transparency pass were live
 *      on the server while the installed client kept painting the old sheet.
 *   2. The `ASSETS.includes(url.pathname)` test compared request paths ('/app/tokens.css')
 *      with the literal relative entries ('./tokens.css'), so it never matched at all —
 *      the offline shell could not be served either. Comparing resolved hrefs fixes that.
 * Bump SHELL when the fallback set changes, not on every deploy: network-first already
 * makes deploys visible, and `activate` deletes every other cache.
 */
const SHELL = 'lifeos-shell-v2';
const ASSETS = ['./', './index.html', './tokens.css', './app.js', './manifest.webmanifest',
                './icon-192.png', './icon-512.png']
  .map((path) => new URL(path, self.location).href);

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL)
      .then((c) => Promise.all(ASSETS.map((u) =>
        fetch(new Request(u, { cache: 'no-cache' })).then((r) => (r && r.ok ? c.put(u, r) : null)),
      )))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET') return;              // POST /dismiss always goes to the network
  // W-48: a spoken debrief is NEVER cached, replayed or even touched by this worker. It is a range-
  // requested stream of something that can be re-rendered (a catch-up Hermes rewrote), and a cached
  // copy would play the old words. Returning without respondWith leaves it to the network, alone.
  if (url.pathname.endsWith('/debrief/audio') || (url.pathname.startsWith('/prep/') && url.pathname.endsWith('/audio')) || (url.pathname.startsWith('/media/') && url.pathname.endsWith('/stream')) || e.request.headers.has('range')) return;
  // Anything that is not one of our own static files is data: never cached, never replayed.
  const cleanHref = `${url.origin}${url.pathname}`;
  const isShell = url.origin === self.location.origin
    && (ASSETS.includes(cleanHref) || url.pathname.endsWith('.png'));
  if (!isShell) return;
  e.respondWith((async () => {
    const cache = await caches.open(SHELL);
    try {
      // Bypass browser heuristic HTTP cache (Caddy serves Last-Modified without Cache-Control)
      // so installed PWAs always revalidate via ETag and see CSS/JS edits immediately.
      const fresh = await fetch(e.request, { cache: 'no-cache' });
      if (fresh && fresh.ok) cache.put(cleanHref, fresh.clone());
      return fresh;
    } catch (err) {
      const hit = await cache.match(cleanHref, { ignoreSearch: true })
        || await cache.match(e.request, { ignoreSearch: true })
        || (e.request.mode === 'navigate' && await cache.match(new URL('./', self.location).href));
      if (hit) return hit;
      throw err;
    }
  })());
});
