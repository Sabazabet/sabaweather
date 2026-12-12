/* SabaWeather Service Worker — v5.1.0 */
const CACHE_NAME = 'sabaweather-static-v5.1.0';
const STATIC_ASSETS = [
  './',
  './index.html',
  './manifest.json',
  './icon.svg',
  './icon-192.png',
  './icon-512.png',
  './apple-touch-icon.png'
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(STATIC_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  /* داده‌های زنده هواشناسی، METAR و نقشه همیشه مستقیم از اینترنت (بدون تداخل کش SW) */
  if (url.origin !== self.location.origin) return;

  /* v5.1.0: فایل کالیبراسیون زنده MOS همیشه ابتدا از اینترنت، در آفلاین از کش */
  if (url.pathname.endsWith('/live-cal.json') || url.pathname.endsWith('live-cal.json')) {
    event.respondWith(
      fetch(req)
        .then(res => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(c => c.put('./live-cal.json', copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match('./live-cal.json').then(r => r || new Response('{}', {status: 503, headers: {'Content-Type': 'application/json; charset=utf-8'}})))
    );
    return;
  }

  /* صفحه اصلی HTML: ابتدا اینترنت (تا آپدیت‌های گیت‌هاب فوری دیده شوند)، در حالت آفلاین از کش
     v5.1.0: ذخیره زیر کلید یکتای './index.html' تا لینک‌های دارای ?loc= و ?lat= کش را تکراری نکنند */
  if (req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('.html')) {
    event.respondWith(
      fetch(req)
        .then(res => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(c => c.put('./index.html', copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match('./index.html').then(m => m || caches.match('./')).then(r => r || new Response('Offline', {status: 503, headers: {'Content-Type': 'text/plain; charset=utf-8'}})))
    );
    return;
  }

  /* آیکون‌ها و مانیفست: سریع از کش + به‌روزرسانی در پس‌زمینه */
  event.respondWith(
    caches.match(req).then(cached => {
      const net = fetch(req).then(res => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(req, copy)).catch(() => {});
        }
        return res;
      }).catch(() => cached || new Response('', {status: 503, statusText: 'Offline'}));
      return cached || net;
    })
  );
});
