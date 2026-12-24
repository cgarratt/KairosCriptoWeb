# 4.13.0 — certificación contable con salvedades
- Registro privado estructurado en 08_INTEGRAL, sin IDs de órdenes ni balances en el código.
- Admitir exclusivamente el grupo documental autorizado de dos compras PUMP, validando importes, comisiones, claves, ausencia de cantidades individuales y puente de las doce operaciones. No fabricar fills ni modificar saldos.
- Preflight en memoria al arrancar Render; no escribe ni publica. Solo publicar si pasa el lector completo y el certificado con salvedades. Borrador conserva consulta parcial.
- Si se publica, Portafolio y Balancer mantienen vista ejecutiva; Órdenes muestra simulación, Historial distingue evidencia agregada. Bloquear escrituras de gestión y configuración del estado calificado; no levantar pivotes/BSI/rotaciones.
- Alcance contable explícito, no prueba de API privada ni certificación integral de fills.
- Rollback: revertir al commit fb0b85577389c80c29883bdb50795c0272b22105, mantener MASTER en BORRADOR si no supera validación.
