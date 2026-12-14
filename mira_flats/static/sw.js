/* Mira Flats service worker: makes the site installable, shows push notifications about
   new listings, and keeps the page openable when the network drops. */
"use strict";
const CACHE = "mira-flats-v1";
const SHELL = ["/", "/manifest.webmanifest", "/icons/icon-192.png", "/icons/badge-96.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key !== CACHE) await caches.delete(key);
    await self.clients.claim();
  })());
});

// Network first for pages, so listings are always current; the cached page is only an offline fallback.
self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET" || req.mode !== "navigate") return;
  event.respondWith((async () => {
    try {
      const res = await fetch(req);
      if (res.ok && new URL(req.url).pathname === "/") {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put("/", copy));
      }
      return res;
    } catch (err) {
      return (await caches.match("/")) || Response.error();
    }
  })());
});

self.addEventListener("push", (event) => {
  let msg = {};
  try { msg = event.data ? event.data.json() : {}; } catch { msg = { body: event.data && event.data.text() }; }
  const opts = {
    body: msg.body || "",
    icon: "/icons/icon-192.png",
    badge: "/icons/badge-96.png",
    data: { url: msg.url || "/" },
    tag: msg.tag,
    renotify: !!msg.tag,
  };
  if (msg.image) opts.image = msg.image;
  event.waitUntil(self.registration.showNotification(msg.title || "Mira Flats", opts));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const win of wins) {
      if (new URL(win.url).origin === self.location.origin && "focus" in win) {
        await win.focus();
        return win.navigate ? win.navigate(url) : undefined;
      }
    }
    return self.clients.openWindow(url);
  })());
});

// Browsers occasionally rotate a subscription; register the new one so alerts keep coming.
// The server carries the old subscription's language over and forgets the old one.
self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil((async () => {
    let sub = event.newSubscription;
    if (!sub) {
      const { public_key } = await (await fetch("/push/key")).json();
      sub = await self.registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: public_key });
    }
    await fetch("/push/subscribe", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ ...sub.toJSON(), replaces: event.oldSubscription ? event.oldSubscription.endpoint : null }),
    });
  })());
});
