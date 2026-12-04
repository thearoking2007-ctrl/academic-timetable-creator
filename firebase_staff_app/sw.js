const CACHE_NAME = 'staff-firebase-v1';
const ASSETS = [
    './index.html',
    './manifest.json',
    'https://cdn-icons-png.flaticon.com/512/3652/3652191.png'
];

self.addEventListener('install', (e) => {
    e.waitUntil(
        caches.open(CACHE_NAME).then(cache => {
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

// Cache-first for local assets, network-first for anything else
self.addEventListener('fetch', (e) => {
    // Ignore firebase DB requests to allow their own SDK to handle offline persistence
    if (e.request.url.includes('firebaseio.com') || e.request.url.includes('googleapis.com')) {
        return;
    }

    e.respondWith(
        caches.match(e.request).then(response => {
            if (response) return response;
            return fetch(e.request).then(networkResponse => {
                // Return network response right away if it's not a GET
                if (e.request.method !== 'GET') return networkResponse;

                return caches.open(CACHE_NAME).then(cache => {
                    cache.put(e.request, networkResponse.clone());
                    return networkResponse;
                });
            }).catch(() => {
                // If offline and not in cache, and it's navigation, return index
                if (e.request.mode === 'navigate') {
                    return caches.match('./index.html');
                }
            });
        })
    );
});
