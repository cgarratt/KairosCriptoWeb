# KairosCriptoWeb 4.10.0 · Balancer híbrido protegido

Rutas existentes /mode/balancer y /pwa/balancer. Cambio compatible con las plantillas y privacidad compartidas. Sin cambios de rutas globales, órdenes, KAC, reservas o saldos. La vista usa las observaciones MCP en USDT ya validadas por el servidor. El cociente de ambos precios es indicativo y no garantiza ejecución en un par directo.

## Plan simulado

1. Conservar la banda relativa publicada y el algoritmo de ventas SOBRE. Compartir el cupo inicial por Tier, excluir BTC y las compras reales pendientes. El inventario publicado ya refleja fills conciliados.
2. Asignar las compras USDT antes de cualquier rotación. Las ventas simuladas financian únicamente la vista condicional. La bandeja conserva la reserva libre publicada. No incluir fondos bloqueados ni compras con el mismo token vendido.
3. Excluir de la rotación las compras de ambos planes, las pendientes y las altcoins bajo el piso relativo de su objetivo. Limitar la venta al excedente de ganancia, Exchange libre, cupo de Tier restante y margen sobre el piso tras el plan USDT y las reservas. Aplicar primero los cálculos verificados y después las alternativas estimadas, en orden de portafolio dentro de cada grupo.
4. Calcular la desviación como la mitad de la suma de las diferencias absolutas entre pesos y objetivos de la cartera cripto. Si el plan USDT ya supera la inicial, omitir rotaciones. En caso contrario el máximo transferible combina el margen de desviación disponible, el exceso sobre la meta del origen y el déficit de BTC. Recalcular con cada propuesta. BTC puede superar su meta sin límite fijo. Los pesos finales incluyen solo las rotaciones verificadas.
5. Mostrar el peso posterior de cada activo. Las propuestas de custodia se mantienen independientes. Antes de operar, conciliar fills, comisiones, precisión del mercado, disponibilidad por plataforma y volver a calcular.

## Datos privados de solo lectura

Se reutiliza el lector de 12_PARAMETROS_KAIROS. Las cuatro reglas BTC_ACCUMULATION deben estar aprobadas. La clave opcional BTC_ACCUMULATION_BASE_<ticker> (PUMP en lugar de PUMPFUN) requiere módulo BALANCER y estado APROBADO. Su valor es JSON privado. Nunca publicar evidencia ni posiciones en el repositorio. No se crean filas automáticamente.

- snapshot debe coincidir con snapshot_id de 01_CONTROL. token y units deben coincidir exactamente con la posición activa. evidence es una referencia de auditoría obligatoria.
- Para kind VERIFIED se exige verified verdadero y principalBTC positivo, después de disposiciones ordinarias y manteniendo el principal tras retiros exclusivos de ganancia. plan contiene start, filled, reserved, pending y pendingProfitUnits en unidades. reserved debe coincidir con las reservas SELL del MASTER. pending incluye pendingProfitUnits. Actualizar la evidencia al cambiar el plan o el snapshot.
- Para kind HYBRID se exige verified falso y estimatedBTC positivo, el total estimado de la posición. Nunca usar la estimación como base verificada.
- Sin evidencia se informa N/D y continúa la estrategia ordinaria. La publicación de bases nuevas exige conciliación independiente. No se incluyen datos de usuario ni se escribe en Sheets.

Pruebas desde la raíz con python -m unittest -v test_unified_balancer. Dependencias de la aplicación existente. Revertir el commit íntegro para restaurar el comportamiento anterior. No se requiere migración de datos.

## 4.9.1 · Alternativas estimadas

Una base híbrida permite calcular cantidades ilustrativas antes de gastos. Si no hay plan vinculado se simula un plan nuevo sobre el saldo publicado. El límite descuenta ventas ordinarias y reservas, considerando conservadoramente cada unidad reservada como ganancia comprometida. Si existe plan se respeta el cupo acumulado. Una compra pendiente o un plan inválido deja la cantidad positiva en N/D. Con base válida y retorno no positivo se muestran ceros. Las alternativas nunca se suman al total verificado, cambian la distribución proyectada, generan órdenes ni sustituyen una compra sin aprobación.

En pantallas de hasta 760 px cada posición ocupa una ficha con token, evaluación, unidades y BTC brutos. Se mantienen los controles de privacidad y la tabla de escritorio.
