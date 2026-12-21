/* 公式発表のお知らせ Service Worker
 * - push受信で通知を表示し、タップで該当発表（#id=...）を開く
 * - キャッシュは最小限（静的ファイルのみ・ネットワーク優先）
 */
"use strict";

var CACHE_NAME = "announcements-v1";
var STATIC_FILES = ["./", "./index.html", "./config.js", "./manifest.webmanifest", "./icon.svg"];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(function (cache) { return cache.addAll(STATIC_FILES); })
      .catch(function () { /* キャッシュ失敗でも動作は続ける */ })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.map(function (key) {
          return key === CACHE_NAME ? null : caches.delete(key);
        }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // announcements.json は常に最新を取りに行く（キャッシュしない）
  if (url.pathname.endsWith("announcements.json") || url.pathname.endsWith("feed.xml")) {
    event.respondWith(fetch(req));
    return;
  }

  // 静的ファイルはネットワーク優先、失敗したらキャッシュ
  event.respondWith(
    fetch(req)
      .then(function (res) {
        if (res && res.ok) {
          var copy = res.clone();
          caches.open(CACHE_NAME).then(function (cache) { cache.put(req, copy); });
        }
        return res;
      })
      .catch(function () {
        return caches.match(req).then(function (cached) {
          return cached || caches.match("./index.html");
        });
      })
  );
});

self.addEventListener("push", function (event) {
  var data = {};
  if (event.data) {
    try {
      data = event.data.json();
    } catch (e) {
      data = { body: event.data.text() };
    }
  }

  var title = data.title || "公式発表のお知らせ";
  var body = data.body || "";
  var id = data.id || "";
  // 該当発表をこのアプリの詳細画面で開く
  var targetUrl = id
    ? new URL("./#id=" + encodeURIComponent(id), self.registration.scope).href
    : (data.url || self.registration.scope);

  var options = {
    body: body,
    icon: "icon.svg",
    badge: "icon.svg",
    tag: id || undefined,
    renotify: !!id,
    data: { url: targetUrl, id: id }
  };

  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var targetUrl = (event.notification.data && event.notification.data.url) || self.registration.scope;

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (clientList) {
      for (var i = 0; i < clientList.length; i++) {
        var client = clientList[i];
        if (client.url.indexOf(self.registration.scope) === 0 && "focus" in client) {
          if ("navigate" in client) {
            return client.navigate(targetUrl).then(function (c) { return c && c.focus(); });
          }
          return client.focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(targetUrl);
      return null;
    })
  );
});
