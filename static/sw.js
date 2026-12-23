/* Service worker Constanta: офлайн-оболочка и кэш статики.
 *
 * Кэшируются только собственная статика и офлайн-страница. Приватные
 * запросы (/api/, /openapi/, /ws/, /media/, /admin/, /internal/) и
 * HTML-навигации не кэшируются: при отсутствии сети навигация отдаёт
 * офлайн-заглушку, а не сохранённую переписку.
 */
const CACHE_VERSION = 'constanta-shell-v1';
const OFFLINE_URL = '/offline/';
const STATIC_PREFIX = '/static/';
const PRIVATE_PREFIXES = [
    '/api/',
    '/openapi/',
    '/ws/',
    '/media/',
    '/admin/',
    '/internal/',
];
const PRECACHE_URLS = [
    OFFLINE_URL,
    '/static/manifest.json',
    '/static/css/style.css',
    '/static/css/chat.css',
    '/static/js/app.js',
    '/static/js/theme.js',
    '/static/js/chat-render.js',
    '/static/js/chat-common.js',
    '/static/js/chat-socket.js',
    '/static/js/notifications.js',
    '/static/icons/icon-192.png',
    '/static/icons/icon-512.png',
    '/static/apple-touch-icon.png',
    '/static/favicon.ico',
];

function isPrivatePath(pathname) {
    return PRIVATE_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

self.addEventListener('install', (event) => {
    event.waitUntil((async () => {
        const cache = await caches.open(CACHE_VERSION);
        await Promise.all(PRECACHE_URLS.map(async (url) => {
            try {
                const response = await fetch(url, { cache: 'reload' });
                if (response && response.ok) {
                    await cache.put(url, response);
                }
            } catch (error) {
                // Один недоступный файл не должен ломать установку SW.
            }
        }));
        await self.skipWaiting();
    })());
});

self.addEventListener('activate', (event) => {
    event.waitUntil((async () => {
        const keys = await caches.keys();
        await Promise.all(
            keys
                .filter((key) => key.startsWith('constanta-') && key !== CACHE_VERSION)
                .map((key) => caches.delete(key))
        );
        await self.clients.claim();
    })());
});

async function handleStatic(request) {
    const cache = await caches.open(CACHE_VERSION);
    const cached = await cache.match(request);
    const networkPromise = fetch(request).then((response) => {
        if (response && response.ok && response.type === 'basic') {
            cache.put(request, response.clone()).catch(() => {});
        }
        return response;
    });
    if (cached) {
        // stale-while-revalidate: отдаём из кэша и обновляем в фоне.
        networkPromise.catch(() => {});
        return cached;
    }
    try {
        return await networkPromise;
    } catch (error) {
        const fallback = await cache.match(request, { ignoreSearch: true });
        if (fallback) return fallback;
        return new Response('/* Нет сети */', {
            status: 504,
            statusText: 'Offline',
            headers: { 'Content-Type': 'text/plain; charset=utf-8' },
        });
    }
}

async function handleNavigation(request) {
    try {
        return await fetch(request);
    } catch (error) {
        const cache = await caches.open(CACHE_VERSION);
        const offline = await cache.match(OFFLINE_URL);
        if (offline) return offline;
        return new Response(
            '<!doctype html><html lang="ru"><meta charset="utf-8">' +
            '<title>Нет сети</title><p>Нет соединения с сервером.</p></html>',
            {
                status: 503,
                headers: { 'Content-Type': 'text/html; charset=utf-8' },
            }
        );
    }
}

self.addEventListener('fetch', (event) => {
    const request = event.request;
    if (request.method !== 'GET') return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;
    if (isPrivatePath(url.pathname)) return;
    if (request.mode === 'navigate') {
        event.respondWith(handleNavigation(request));
        return;
    }
    if (url.pathname.startsWith(STATIC_PREFIX)) {
        event.respondWith(handleStatic(request));
    }
});

self.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});
