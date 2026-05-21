self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open('skw-cache').then((cache) => cache.addAll([
      '/',
      '/static/logo.png'
    ])),
  );
});

self.addEventListener('fetch', (e) => {
  e.respondWith(
    caches.match(e.request).then((response) => response || fetch(e.request)),
  );
});