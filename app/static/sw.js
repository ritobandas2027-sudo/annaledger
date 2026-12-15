// Offline support: pages are fetched from the network first and the last good copy is kept,
// so tonight's plan, buy list and stock count stay readable if the kitchen Wi-Fi drops.
const VERSION = "annaledger-__VERSION__";
const SHELL = ["/static/style.css?v=__VERSION__", "/static/app.js?v=__VERSION__", "/static/charts.js?v=__VERSION__", "/static/ask.js?v=__VERSION__",
  "/static/fonts/tenor-sans-latin.woff2",
  "/static/chart.umd.js", "/static/fonts/manrope-latin.woff2", "/static/icon.svg", "/offline"];
const PAGES = ["/", "/buy", "/inventory", "/insights", "/more"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) return;
  if (url.pathname.startsWith("/static/")) {
    // Only keep good copies: a 502/503 from the host while it wakes up must never be
    // cached as the stylesheet, or every later visit renders unstyled.
    e.respondWith(caches.match(req).then((hit) => hit || fetch(req).then((res) => {
      if (res.ok && res.type === "basic") { const copy = res.clone(); caches.open(VERSION).then((c) => c.put(req, copy)); }
      return res;
    })));
    return;
  }
  if (req.mode === "navigate") {
    e.respondWith(fetch(req).then((res) => {
      if (res.ok && PAGES.includes(url.pathname)) {
        const copy = res.clone();
        // Keep one copy per page, without the one-off ?msg= toast.
        const key = url.pathname + (url.searchParams.get("d") ? "?d=" + url.searchParams.get("d") : "");
        caches.open(VERSION).then((c) => c.put(key, copy));
      }
      return res;
    }).catch(() => caches.match(url.pathname + (url.searchParams.get("d") ? "?d=" + url.searchParams.get("d") : ""))
      .then((hit) => hit || caches.match(url.pathname)).then((hit) => hit || caches.match("/offline"))));
  }
});
