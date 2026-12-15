# despachos-logrono

Motor de búsqueda automática de locales y oficinas en alquiler en Logroño para una clínica de psicología.

- `scripts/actualizar_despachos.py`: descarga los anuncios de Idealista (vía Apify), los compara con los anteriores, evalúa los nuevos con Gemini y guarda todo en `datos.json`.
- `.github/workflows/actualizar.yml`: lo ejecuta lunes, miércoles y viernes a las 08:00 (hora de España) y guarda `datos.json` si cambia. También se puede lanzar a mano desde la pestaña **Actions**.
- Necesita dos secretos del repositorio: `APIFY_TOKEN` y `GEMINI_API_KEY`.
