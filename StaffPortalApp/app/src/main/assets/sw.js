const CACHE_NAME = 'staff-firebase-v2'; // Incremented version
const ASSETS = [
    './manifest.json',
    'https://cdn-icons-png.flaticon.com/512/3652/3652191.png'
];

self.addEventListener('install', (e) => {
    e.waitUntil(
        caches.open(CACHE_NAME).then(cache => {
            // Pre-cache all assets except index.html
            return cache.addAll(ASSETS);
        })
    );
    self.skipWaiting();
});

self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then(keys => Promise.all(
            keys.map(k => {
                if (k !== CACHE_NAME) return caches.delete(k);
            })
        ))
    );
    self.clients.claim();
});

self.addEventListener('fetch', (e) => {
    // Special handling for index.html: Network first, then cache
    if (e.request.url.endsWith('index.html')) {
        e.respondWith(
            fetch(e.request)
                .then(networkResponse => {
                    // If we get a valid response, cache it and return it
                    if (networkResponse.ok) {
                        return caches.open(CACHE_NAME).then(cache => {
                            cache.put(e.request, networkResponse.clone());
                            return networkResponse;
                        });
                    }
                    // If network fails, try to get it from the cache
                    return caches.match(e.request);
                })
                .catch(() => {
                    // If network and cache fail, return the cached index if available
                    return caches.match(e.request);
                })
        );
        return;
    }

    // Ignore firebase DB requests
    if (e.request.url.includes('firebaseio.com') || e.request.url.includes('googleapis.com')) {
        return;
    }

    // Cache-first for all other assets
    e.respondWith(
        caches.match(e.request).then(response => {
            if (response) return response;
            return fetch(e.request).then(networkResponse => {
                if (e.request.method !== 'GET') return networkResponse;
                return caches.open(CACHE_NAME).then(cache => {
                    cache.put(e.request, networkResponse.clone());
                    return networkResponse;
                });
            });
        })
    );
});
