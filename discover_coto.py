"""
discover_coto.py
-----------------
Script de UNA SOLA VEZ para entender cómo Coto entrega los datos de producto.

Qué hace:
1. Abre la URL de producto (o de categoría) con un browser headless real (Playwright).
2. Mientras carga, escucha TODAS las respuestas de red y guarda las que son JSON
   en /home/claude/coto_scraper/network_dump/ -> así vemos si hay una API interna
   que devuelve nombre, marca, EAN, descripción, etc. en formato prolijo.
3. Guarda el HTML ya renderizado (post-JS) en rendered.html.
4. Busca bloques <script type="application/ld+json"> (metadata SEO tipo schema.org)
   y los imprime — muchos e-commerce ponen ahí EAN (gtin13), marca, descripción, etc.

Instalación (correr UNA vez en tu máquina, no en este sandbox):
    pip install playwright beautifulsoup4
    playwright install chromium

Uso:
    python discover_coto.py "https://www.coto.com.ar/productos/agua-sin-gas-mineral-villavicencio-2000c-/_/R-00574450-00574450-200"
"""

import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

OUT_DIR = Path(__file__).parent / "network_dump"
OUT_DIR.mkdir(exist_ok=True)


def is_probably_json(content_type: str) -> bool:
    return "json" in (content_type or "").lower()


def main(url: str):
    captured = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            )
        )

        def on_response(response):
            try:
                ctype = response.headers.get("content-type", "")
                if is_probably_json(ctype) and response.status == 200:
                    body = response.text()
                    captured.append({"url": response.url, "body": body})
            except Exception:
                # algunas respuestas no se pueden leer (redirects, etc). Las ignoramos.
                pass

        page.on("response", on_response)

        print(f"-> Navegando a {url}")
        page.goto(url, wait_until="networkidle", timeout=45000)

        # Scroll para disparar lazy-loading / infinite scroll si lo hay
        page.mouse.wheel(0, 3000)
        page.wait_for_timeout(2000)

        html = page.content()
        browser.close()

    # 1) Guardar HTML renderizado completo
    rendered_path = Path(__file__).parent / "rendered.html"
    rendered_path.write_text(html, encoding="utf-8")
    print(f"-> HTML renderizado guardado en {rendered_path}")

    # 2) Guardar cada respuesta JSON capturada en un archivo separado
    print(f"-> Se capturaron {len(captured)} respuestas JSON de red")
    for i, item in enumerate(captured):
        # nombre de archivo simple basado en la url
        safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", item["url"])[-80:]
        fname = OUT_DIR / f"{i:03d}_{safe_name}.json"
        try:
            parsed = json.loads(item["body"])
            fname.write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            fname.write_text(item["body"], encoding="utf-8")
        print(f"   [{i:03d}] {item['url']}")

    # 3) Buscar JSON-LD (schema.org Product) en el HTML renderizado
    soup = BeautifulSoup(html, "html.parser")
    ld_scripts = soup.find_all("script", type="application/ld+json")
    print(f"\n-> Se encontraron {len(ld_scripts)} bloques JSON-LD")
    for i, script in enumerate(ld_scripts):
        try:
            data = json.loads(script.string or "{}")
        except Exception:
            continue
        ld_path = Path(__file__).parent / f"jsonld_{i}.json"
        ld_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"   Guardado en {ld_path} (@type={data.get('@type')})")

    print(
        "\n== SIGUIENTE PASO ==\n"
        "Revisá network_dump/*.json (¿alguno tiene nombre/marca/EAN/descripción prolijo?)\n"
        "y los archivos jsonld_*.json. Pasame el contenido (o pegámelo en el chat) y con eso\n"
        "termino el scraper definitivo apuntando a la mejor fuente."
    )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Uso: python discover_coto.py <url_de_producto_o_categoria>")
        sys.exit(1)
    main(sys.argv[1])
