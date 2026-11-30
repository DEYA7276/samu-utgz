// Service Worker PWA para SAMU UTGZ - Offline avanzado, Background Sync y Web Push
const CACHE = 'samu-pwa-v3.0.10';
const ASSETS = [
  '/',
  '/index.html',
  '/static/style.css?v=3.0.10',
  '/static/app.js?v=3.0.10',
  '/manifest.webmanifest',
  '/static/assets/samu-original.png',
  '/static/assets/icon-192.png',
  '/static/assets/icon-512.png',
  '/static/assets/utgz-logo.png',
  '/static/assets/logo-utgz.png'
];

// Cola de peticiones offline (Background Sync)
const SYNC_TAG = 'samu-offline-queue';
const SYNC_STORE = 'samu-offline-requests';

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE).then(async cache => {
      await Promise.allSettled(
        ASSETS.map(url => fetch(url).then(res => {
          if (res.ok) return cache.put(url, res);
        }))
      );
    }).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

// ─── F17: Offline avanzado — interceptar API de estudiante ───────────────────
self.addEventListener('fetch', event => {
  const req = event.request;
  const url = new URL(req.url);

  if (url.origin !== self.location.origin) return;

  // Descargas de PDF: red directa
  if (url.pathname.startsWith('/descargar/')) return;

  // Endpoints de API del estudiante que pueden encolarse offline
  const offlineCapable = [
    '/api/estudiante/solicitudes',
    '/api/estudiante/mensajes'
  ];
  const isOfflineCapable = req.method === 'POST' && offlineCapable.some(p => url.pathname.startsWith(p));

  if (url.pathname.startsWith('/api/')) {
    if (isOfflineCapable) {
      // Intentar red; si falla encolar para Background Sync
      event.respondWith(
        fetch(req.clone()).catch(async () => {
          await enqueueOfflineRequest(req.clone());
          return new Response(JSON.stringify({
            ok: false,
            offline: true,
            mensaje: 'Sin conexion. Tu solicitud se enviara cuando recuperes internet.'
          }), { status: 202, headers: { 'Content-Type': 'application/json' } });
        })
      );
    }
    // Otros endpoints de API: red directa
    return;
  }

  // SPA routing (HTML): red primero, fallback a cache
  if (req.mode === 'navigate' || req.headers.get('accept')?.includes('text/html')) {
    event.respondWith(
      fetch(req).catch(() => caches.match('/index.html') || caches.match('/'))
    );
    return;
  }

  // Archivos estaticos: cache-first con stale-while-revalidate
  event.respondWith(
    caches.match(req).then(cached => {
      const netFetch = fetch(req).then(res => {
        if (res.ok && req.method === 'GET') {
          const clone = res.clone();
          caches.open(CACHE).then(c => c.put(req, clone));
        }
        return res;
      }).catch(() => null);
      return cached || netFetch;
    })
  );
});

// ─── Background Sync ─────────────────────────────────────────────────────────
async function enqueueOfflineRequest(req) {
  try {
    const body = await req.text();
    const queued = JSON.parse(localStorage?.getItem(SYNC_STORE) || '[]');
    queued.push({ url: req.url, method: req.method, body, headers: Object.fromEntries(req.headers.entries()), ts: Date.now() });
    // Guardamos en IndexedDB via postMessage a clients
    self.clients.matchAll().then(clients => clients.forEach(c => c.postMessage({ type: 'OFFLINE_ENQUEUE', url: req.url })));
  } catch (e) {}
}

self.addEventListener('sync', event => {
  if (event.tag === SYNC_TAG) {
    event.waitUntil(flushOfflineQueue());
  }
});

async function flushOfflineQueue() {
  // Notificar a los clientes para que procesen la cola almacenada en localStorage
  const clients = await self.clients.matchAll({ type: 'window' });
  clients.forEach(c => c.postMessage({ type: 'FLUSH_OFFLINE_QUEUE' }));
}

// ─── F18: Web Push — mostrar notificacion al recibir ─────────────────────────
self.addEventListener('push', event => {
  let data = { title: 'SAMU UTGZ', body: 'Tienes una notificacion nueva.' };
  try { data = event.data.json(); } catch (e) {}
  event.waitUntil(
    self.registration.showNotification(data.title || 'SAMU UTGZ', {
      body: data.body || '',
      icon: data.icon || '/static/assets/icon-192.png',
      badge: '/static/assets/icon-192.png',
      tag: 'samu-notificacion',
      renotify: true,
      data: { url: data.url || '/portal-estudiante' }
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const target = event.notification.data?.url || '/portal-estudiante';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clients => {
      const existing = clients.find(c => c.url.includes(self.location.origin));
      if (existing) return existing.focus();
      return self.clients.openWindow(target);
    })
  );
});
