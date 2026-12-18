// ServerDeck phone app: everything comes live from the PC; only the "can't reach it" page is kept,
// so the app opens to a helpful message instead of the browser's error when Tailscale is off.
const CACHE = "serverdeck-v1";
self.addEventListener("install", (ev) => {
  ev.waitUntil(caches.open(CACHE).then((c) => c.addAll(["/offline.html", "/icon-192.png"])));
  self.skipWaiting();
});
self.addEventListener("activate", (ev) => {
  ev.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener("fetch", (ev) => {
  if (ev.request.mode !== "navigate") return;          // API calls and files: straight to the network
  ev.respondWith(fetch(ev.request).catch(() => caches.match("/offline.html")));
});
