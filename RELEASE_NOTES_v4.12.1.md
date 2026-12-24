# 4.12.1 — aviso contextual Órdenes / Historial
- Las cuatro rutas GET HTML autenticadas de Órdenes e Historial muestran una página específica cuando el lector devuelve SHEET_NOT_PUBLISHED. Mantienen HTTP 503, sin acceso a datos operativos ni cambios de estado.
- Navegación al Balancer y Portafolio en el canal correspondiente. Ocultar encabezado Spot en la página de bloqueo: no hay valoración de mercado.
- Otros errores y rutas API conservan su tratamiento de seguridad. Sin cambios de MASTER, reglas, posiciones ni motores.
- Rollback al commit 74a74836feffc1209ae44a38dd9e6e6007b35279.
