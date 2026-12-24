# KairosCriptoWeb / PWA 4.11.1 — vista parcial autorizada
Expediente KCR-PORT7-20261224-01. MASTER conserva BORRADOR; el comentario debe contener VISTA_PARCIAL_WEB_PWA_AUTORIZADA. No equivale a PUBLICADO.
- Las cuatro rutas autenticadas GET de Portafolio/Balancer pueden mostrar el borrador actual tras validar universo, targets, custodia, unidades, costo, caja cero declarada y reglas de seguridad. No se bind a estado operativo ni se modifica el parser canónico.
- Binance Spot MCP 7 pares, observación fresca; fallo de mercado muestra N/D sin ocultar inventario.
- Balancer solo simulación con motor protegido y cero caja inicial. HYPE transitorio bloqueado; BTC acumulación N/D. Ventas hipotéticas brutas no son caja real.
- Órdenes, settings de escritura, API operativa y KairosInvest no reciben el borrador. Sin caché de inventario ni saldos hardcoded.
- Reversión: retirar marcador del comentario o revertir commit al 9b5c3a60a191447c50a4379499d6300e1cbeca57 sin cambiar los saldos.
- Pruebas unitarias dirigidas del adaptador; validar Render y sesión autenticada antes de declarar E2E.
