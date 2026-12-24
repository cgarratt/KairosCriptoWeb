# KairosCriptoWeb / PWA 4.11.2 — hotfix responsive
- Corregir el ancho intrínseco del grid de la vista parcial. Su contenido queda limitado al viewport.
- A 820 px o menos, las filas de inventario, custodia, simulación y ponderación se presentan como tarjetas de dos columnas con etiquetas; indicadores 2x2 (1 columna a 340 px). Escritorio conserva tablas y scroll interno.
- Se conservan los atributos de privacidad y el tema existente. Sin cambios a inventario, reglas, MASTER, API ni gates.
- Prueba Chromium local sobre estructura representativa a 320/375/390/430/820/1280 px y escala 100/130%, sin overflow horizontal del documento. Safari/iPhone real pendiente de validación.
- Rollback: revertir a 153577403ad6e68cfd2a26a176ce989fb177c591.
