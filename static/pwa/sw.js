// Route-scoped offline message. Keep authenticated pages and APIs network-only.
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  const isPortfolio = url.pathname === '/pwa/' || url.pathname === '/pwa/portafolio' || url.pathname === '/pwa/balancer';
  if (event.request.mode !== 'navigate' || url.origin !== self.location.origin || !isPortfolio) return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    'Sin conexión. Vuelve a conectarte para consultar tu Portafolio o Balancer Kairos.',
    {status: 503, headers: {'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store'}}
  )));
});
