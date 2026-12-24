# despachos-logrono

Busca automáticamente locales y oficinas en alquiler en Logroño para una clínica de psicología, los evalúa con Gemini según los criterios de la clínica y del Registro Sanitario de La Rioja, y los muestra en una web con filtros.

- `scripts/actualizar_despachos.py alquiler|venta`: descarga los anuncios de Idealista (vía Apify), los compara con los anteriores, evalúa los nuevos con Gemini (prompt en `PROMPT`) y guarda todo en `datos.json`. Lo que pasa de 1.150 €/mes se descarta sin consultar a Gemini.
- `.github/workflows/actualizar.yml`: lo ejecuta lunes, miércoles y viernes a las 08:00 (hora de España) y guarda `datos.json` si cambia. También se puede lanzar a mano desde la pestaña **Actions**.
- `venta.json`: lo mismo para compra (pestaña «Comprar»), de momento sin tope de precio. Como el plan gratuito de Gemini da 500 consultas al día, en venta se evalúan como mucho 150 anuncios por ejecución.
- `index.html`: la web, con pestañas Alquilar y Comprar y un resumen de precios típicos y €/m² por barrio. Lee `datos.json` y permite filtrar por zona, presupuesto, tipo, puntuación y ver descartados o retirados.
- Necesita dos secretos del repositorio: `APIFY_TOKEN` y `GEMINI_API_KEY`.

## Publicar la web (una sola vez)

En GitHub: **Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main` / `(root)` → Save**. A los pocos minutos la web queda en `https://mariagilpsicologa-rgb.github.io/despachos-logrono/` y se actualiza sola cada vez que el workflow guarda `datos.json`.

## Cambiar los criterios

Edita el texto de `PROMPT` en `scripts/actualizar_despachos.py` y sube en 1 `VERSION_CRITERIOS`: en la siguiente ejecución se vuelven a evaluar todos los anuncios activos.
