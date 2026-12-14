# scrapper-coto

Scraper del catálogo de **Coto Digital** escrito en Python con Playwright. Junta los datos de cada producto (nombre, marca, EAN, PLU, si es sin TACC, categorías e imagen) para precargar el catálogo de un sistema de gestión comercial, sin cargar productos a mano.

## Cómo funciona

- El sitio está armado con Angular y no expone una API ni JSON-LD útil. Por eso el scraper **renderiza la página con Playwright (Chromium)** y extrae los datos del DOM con BeautifulSoup.
- `discover_coto.py` fue la etapa de investigación: guarda el HTML renderizado y un volcado de las requests de red (`network_dump/`) para confirmar de dónde sale cada dato.
- `scrape_coto.py` recorre fichas de producto o listados de una categoría y exporta todo a CSV.
- Hace **una request por segundo aproximadamente** (`DELAY_SECONDS`) para no sobrecargar el sitio.

## Salida

`productos_coto.csv`:

| url | titulo | descripcion | marca | sin_tacc | ean | plu | categorias | imagen_url |
|---|---|---|---|---|---|---|---|---|

## Uso

```bash
pip install playwright beautifulsoup4 pandas
playwright install chromium

python scrape_coto.py --start-url "https://www.coto.com.ar/productos/..." --max-productos 50
python scrape_coto.py --categoria-url "https://www.coto.com.ar/..." --max-productos 500
```

## Estado

Los selectores de la ficha de producto están confirmados contra el HTML real. Falta terminar de confirmar el recorrido de categorías a gran escala.

> Proyecto con fines de aprendizaje y uso propio. Respetá los términos de uso del sitio.

---
Hecho por [Nicolás Rolón](https://www.linkedin.com/in/nicolas-rolon/).
