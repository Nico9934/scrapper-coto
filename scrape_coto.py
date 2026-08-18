"""
scrape_coto.py
--------------
Scraper de productos de Coto Digital para alimentar Gestión Digital / FlexCore.

Campos objetivo por producto:
    - titulo / nombre
    - descripcion
    - marca
    - sin_tacc (bool)
    - ean
    - imagen_url
    - url (referencia)

ESTADO: selectores de la ficha de producto ya confirmados contra HTML real
(no hay API ni JSON-LD útil, todo viene armado por Angular en el DOM).
Lo que falta terminar de confirmar es el recorrido de categorías/listados
para juntar las URLs de producto a gran escala (ver collect_product_urls_from_category).

Instalación:
    pip install playwright beautifulsoup4 pandas
    playwright install chromium

Uso:
    python scrape_coto.py --start-url "https://www.coto.com.ar/productos/..." --max-productos 50
    python scrape_coto.py --categoria-url "https://www.coto.com.ar/..." --max-productos 500
"""

import argparse
import csv
import re
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright, Page
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Ser buen vecino: 1 request "efectivo" por segundo aprox, como recomendaba
# el README del scraper viejo de Coto. Ajustalo si ves que no pasa nada raro.
DELAY_SECONDS = 1.2

PRODUCT_URL_RE = re.compile(r"/productos/[^/]+/_/R-([0-9]+)-([0-9]+)-([0-9]+)")


@dataclass
class Producto:
    url: str
    titulo: Optional[str] = None
    descripcion: Optional[str] = None
    marca: Optional[str] = None
    sin_tacc: Optional[bool] = None
    ean: Optional[str] = None
    categorias: Optional[str] = None  # breadcrumb, ej "Bebidas > Aguas > Aguas y Sodas"
    imagen_url: Optional[str] = None


def plu_from_url(url: str) -> Optional[str]:
    """
    Extrae el PLU embebido en la URL (confirmado: NO es el EAN de barras,
    es el código interno de Coto). Ej: /_/R-00574450-00574450-200 -> "574450"
    Sirve como fallback si por algún motivo no lo pudimos leer del texto de
    la ficha (PLU: X | EAN: Y).
    """
    m = PRODUCT_URL_RE.search(url)
    if m:
        return m.group(1).lstrip("0") or "0"
    return None


PLU_EAN_RE = re.compile(r"PLU:\s*(\d+)\s*\|\s*EAN:\s*(\d+)")


def extract_caracteristicas(soup: BeautifulSoup) -> dict:
    """
    Parsea la tabla de ficha técnica (table.tblData). Cada fila viene como
    "<span style='font-weight:bold'>CLAVE</span>: valor" dentro de un <td>.
    Devolvemos un dict {CLAVE: valor} en mayúsculas para no depender de qué
    atributos le puso Coto a este producto en particular (MARCA siempre está,
    SIN TACC solo aparece en los productos que lo declaran).
    """
    caracteristicas = {}
    tabla = soup.select_one("table.tblData")
    if not tabla:
        return caracteristicas

    for row in tabla.select("tr"):
        texto = row.get_text(" ", strip=True)
        # formato esperado: "CLAVE: valor"
        if ":" in texto:
            clave, _, valor = texto.partition(":")
            caracteristicas[clave.strip().upper()] = valor.strip()
    return caracteristicas


def extract_from_dom(soup: BeautifulSoup) -> dict:
    """
    Extracción principal por selectores CSS reales, confirmados contra el
    HTML renderizado real de una ficha de producto de Coto Digital.
    """
    data = {}

    # Contenedor principal con los data-attributes de Constructor.io
    # (motor de recomendaciones/analytics que usa Coto) -> nos regala
    # id interno, nombre y precio ya limpios, sin parsear texto.
    contenedor = soup.select_one("[data-cnstrc-product-detail]")
    if contenedor:
        item_id = contenedor.get("data-cnstrc-item-id")  # ej: "prod00574450"
        if item_id:
            data["id_interno"] = item_id.replace("prod", "")
        if contenedor.get("data-cnstrc-item-name"):
            data["titulo"] = contenedor.get("data-cnstrc-item-name").strip()

    # Título visible (fallback/confirmación del anterior)
    titulo_el = soup.select_one("h2.title")
    if titulo_el:
        data.setdefault("titulo", titulo_el.get_text(strip=True))

    # PLU + EAN: "PLU: 574450 | EAN: 7799155000197"
    rating_wrap = soup.select_one(".rating-wrap")
    if rating_wrap:
        m = PLU_EAN_RE.search(rating_wrap.get_text(" ", strip=True))
        if m:
            data["plu"] = m.group(1)
            data["ean"] = m.group(2)

    # Descripción: el <p> que sigue al <h4>Descripción del producto</h4>
    for h4 in soup.find_all("h4"):
        if "descripción del producto" in h4.get_text(strip=True).lower():
            p = h4.find_next_sibling("p")
            if p:
                data["descripcion"] = p.get_text(strip=True)
            break

    # Ficha técnica (tabla) -> de ahí saco MARCA y cualquier otro atributo
    caracteristicas = extract_caracteristicas(soup)
    if "MARCA" in caracteristicas:
        data["marca"] = caracteristicas["MARCA"]
    data["_caracteristicas_raw"] = caracteristicas  # por si aparecen más campos útiles

    # Imagen principal en alta resolución
    img_el = soup.select_one(".img-big-wrap img.image")
    if img_el and img_el.get("src"):
        data["imagen_url"] = img_el.get("src")

    # Breadcrumb de categorías (Bebidas > Bebidas sin Alcohol > Aguas > Aguas y Sodas)
    categorias = [
        a.get_text(strip=True)
        for a in soup.select(".account-links a.selected")
    ]
    if categorias:
        data["categorias"] = " > ".join(categorias)

    return data


def detect_sin_tacc(soup: BeautifulSoup, caracteristicas: dict, extra_text: str = "") -> bool:
    """
    SIN TACC se detecta en dos capas:
    1. Si la ficha técnica (tabla) tiene una fila con clave que contenga
       "TACC" (ej: "SIN TACC: SI") -> la más confiable.
    2. Fallback: buscamos la mención "sin tacc" en el texto visible de toda
       la página (descripción, badges, etc.) por si Coto no la pone en la
       tabla sino como ícono/badge suelto.
    """
    for clave in caracteristicas:
        if "TACC" in clave:
            return True
    text = soup.get_text(" ", strip=True).lower() + " " + extra_text.lower()
    return "sin tacc" in text or "sin-tacc" in text


def _limpiar_placeholder(valor: Optional[str]) -> Optional[str]:
    """
    Coto usa "----" (o variantes con distinta cantidad de guiones) como
    placeholder cuando no completaron un campo. Lo normalizamos a None para
    no ensuciar la base de Gestión Digital con basura.
    """
    if valor is None:
        return None
    limpio = valor.strip()
    if not limpio or re.fullmatch(r"-{2,}", limpio):
        return None
    return limpio


def esperar_producto_correcto(page: Page, plu_esperado: Optional[str], timeout_ms: int = 12000) -> bool:
    """
    Espera hasta que el PLU visible en la página (texto "PLU: XXXXXX") coincida
    con el PLU esperado según la URL. Esto evita el "bleeding" de datos: sin
    esta validación, si Angular no termina de actualizar el DOM a tiempo, el
    script podía leer el h2.title / descripción del producto ANTERIOR que
    seguía en el DOM, y guardarlo con la URL/EAN del producto nuevo.
    """
    if not plu_esperado:
        # si no pudimos derivar el PLU de la URL, no hay con qué comparar
        page.wait_for_timeout(500)
        return True

    elapsed = 0
    intervalo_ms = 500
    while elapsed <= timeout_ms:
        html = page.content()
        if f"PLU: {plu_esperado}" in html or f"PLU:{plu_esperado}" in html:
            return True
        page.wait_for_timeout(intervalo_ms)
        elapsed += intervalo_ms
    return False


def scrape_product(page: Page, url: str, reintentos: int = 2) -> Producto:
    ultimo_error = None
    plu_esperado = plu_from_url(url)

    for intento in range(1, reintentos + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_selector("h2.title", timeout=15000)

            if not esperar_producto_correcto(page, plu_esperado, timeout_ms=12000):
                raise RuntimeError(
                    f"el PLU visible nunca coincidió con el esperado ({plu_esperado}); "
                    "posible bleeding de la página anterior"
                )

            html = page.content()
            soup = BeautifulSoup(html, "html.parser")

            data = extract_from_dom(soup)
            caracteristicas = data.get("_caracteristicas_raw", {})

            titulo = _limpiar_placeholder(data.get("titulo"))
            if not titulo:
                # Si ni el título salió, lo más probable es que la página no
                # haya terminado de renderizar -> vale la pena reintentar.
                raise RuntimeError("no se encontró título; posible carga incompleta")

            # Doble chequeo: el PLU que quedó extraído en `data` (leído del
            # texto "PLU: X | EAN: Y") también tiene que coincidir con la URL.
            plu_extraido = data.get("plu")
            if plu_esperado and plu_extraido and plu_extraido != plu_esperado:
                raise RuntimeError(
                    f"PLU extraído ({plu_extraido}) no coincide con el de la URL ({plu_esperado}); "
                    "descarto esta lectura por posible bleeding"
                )

            return Producto(
                url=url,
                titulo=titulo,
                descripcion=_limpiar_placeholder(data.get("descripcion")),
                marca=_limpiar_placeholder(data.get("marca")),
                ean=_limpiar_placeholder(data.get("ean")),
                categorias=_limpiar_placeholder(data.get("categorias")),
                imagen_url=data.get("imagen_url"),
                sin_tacc=detect_sin_tacc(soup, caracteristicas, data.get("descripcion") or ""),
            )
        except Exception as e:
            ultimo_error = e
            if intento < reintentos:
                print(f"   (aviso) intento {intento} falló ({e}); reintentando...")
                page.wait_for_timeout(1500)
            continue

    raise RuntimeError(f"no se pudo scrapear {url} tras {reintentos} intentos: {ultimo_error}")


def esperar_productos_reales(page: Page, timeout_ms: int = 15000, intervalo_ms: int = 1000) -> bool:
    """
    Espera activamente hasta que aparezca en el HTML al menos una URL que
    matchee el patrón REAL de producto (/_/R-XXXXXXXX-XXXXXXXX-XXX), no
    cualquier link que contenga '/productos/' (eso también matchea el menú y
    el footer, que están desde el primer instante y no sirven como señal de
    que la grilla de productos ya cargó).
    """
    elapsed = 0
    while elapsed <= timeout_ms:
        html = page.content()
        if PRODUCT_URL_RE.search(html):
            return True
        page.wait_for_timeout(intervalo_ms)
        elapsed += intervalo_ms
    return False


TOTAL_PRODUCTOS_RE = re.compile(r"(\d[\d.]*)\s+productos?\s+encontrados?", re.IGNORECASE)


def leer_total_declarado(page: Page) -> Optional[int]:
    """
    Coto muestra "X productos encontrados" arriba de la grilla de cada
    categoría. Lo capturamos para poder comparar contra lo que realmente
    juntamos al final -- así detectamos si la paginación se cortó antes de
    tiempo (ej. el botón "Siguiente" falló silenciosamente) en vez de confiar
    ciegamente en que "no hay botón Siguiente" siempre significa que se
    terminó la categoría.
    """
    html = page.content()
    m = TOTAL_PRODUCTOS_RE.search(html)
    if not m:
        return None
    try:
        return int(m.group(1).replace(".", ""))
    except ValueError:
        return None


def collect_product_urls_from_category(page: Page, categoria_url: str, max_productos: int) -> list[str]:
    """
    Entra a una categoría y junta los <a href="/productos/..."> reales de las
    cards (catalogue-product / mini-product-card). CONFIRMADO contra HTML
    real de Coto: estas cards sí tienen href, no hace falta clickear en ellas.

    La paginación de Coto es por NÚMERO DE PÁGINA (1, 2, 3... 106, "Siguiente"),
    no infinite scroll. Así que acá clickeamos "Siguiente" repetidas veces,
    parseando los <a href> de cada página, hasta juntar max_productos o hasta
    que no haya más páginas.
    """
    page.goto(categoria_url, wait_until="domcontentloaded", timeout=45000)

    # Esperamos a que carguen los productos para poder leer el total declarado
    # ("X productos encontrados"), que usamos después para verificar cobertura.
    esperar_productos_reales(page, timeout_ms=15000)
    total_declarado = leer_total_declarado(page)
    if total_declarado is not None:
        print(f"      Coto declara {total_declarado} productos en esta categoría")
    else:
        print("      (aviso) no pude leer el total declarado por Coto para esta categoría")

    urls: set[str] = set()
    pagina = 1
    max_paginas_sin_avance = 2  # si 2 clicks seguidos no traen nada nuevo, cortamos
    paginas_sin_avance = 0

    while len(urls) < max_productos and paginas_sin_avance < max_paginas_sin_avance:
        hay_productos = esperar_productos_reales(page, timeout_ms=15000)
        if not hay_productos:
            print(f"      página {pagina} no mostró productos reales en 15s, recargando y reintentando...")
            try:
                page.reload(wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
            hay_productos = esperar_productos_reales(page, timeout_ms=15000)

        if not hay_productos:
            print(f"      página {pagina}: no cargó ningún producto tras reintentar -> corto acá")
            break

        html = page.content()
        soup = BeautifulSoup(html, "html.parser")
        before = len(urls)

        for a in soup.select("a[href*='/productos/']"):
            href = a.get("href")
            if href and PRODUCT_URL_RE.search(href):
                full_url = href if href.startswith("http") else f"https://www.coto.com.ar{href}"
                urls.add(full_url)

        nuevos = len(urls) - before
        print(f"      página {pagina}: {nuevos} productos nuevos (total {len(urls)})")

        if len(urls) >= max_productos:
            break

        # Buscamos el botón/link "Siguiente". Puede haber más de un elemento
        # que matchee el texto (ej. versión mobile oculta con CSS), así que
        # filtramos por el que esté realmente visible antes de clickear.
        candidatos = page.query_selector_all(
            "a:has-text('Siguiente'):not([disabled]), button:has-text('Siguiente'):not([disabled])"
        )
        siguiente = None
        for candidato in candidatos:
            try:
                if candidato.is_visible():
                    siguiente = candidato
                    break
            except Exception:
                continue

        if not siguiente:
            print("      no hay botón 'Siguiente' visible -> fin de la categoría")
            break

        try:
            siguiente.scroll_into_view_if_needed(timeout=5000)
            siguiente.click(timeout=8000)
            page.wait_for_timeout(1500)
            pagina += 1
        except Exception as e:
            print(f"      (aviso) no pude clickear 'Siguiente' ({e}); reintento con click forzado")
            try:
                siguiente.click(timeout=5000, force=True)
                page.wait_for_timeout(1500)
                pagina += 1
            except Exception as e2:
                print(f"      (aviso) tampoco funcionó el click forzado: {e2}")
                break

        if nuevos == 0:
            paginas_sin_avance += 1
        else:
            paginas_sin_avance = 0

    if total_declarado is not None:
        diferencia = total_declarado - len(urls)
        if diferencia > 0:
            print(
                f"      ATENCIÓN: Coto declaraba {total_declarado} productos pero solo se "
                f"juntaron {len(urls)} ({diferencia} sin cubrir) -> revisar esta categoría"
            )
        else:
            print(f"      OK: cobertura completa ({len(urls)}/{total_declarado})")

    return list(urls)[:max_productos]


# Categorías con URL real confirmada. Sirven como semilla para recorrer el
# catálogo. "Bebidas" se sacó porque ya se scrapeó por separado (bebidas.csv).
# "Textil" y "Hogar" se sacaron a pedido -- no le interesan a Nico por ahora.
#
# El patrón de URL es uniforme: /productos/categorias/catalogo-{slug}/catv{ID}
# Confirmado para Almacén, Congelados, Limpieza, Perfumería, Electro, Textil,
# Hogar y Aire Libre. "Frescos" (catv00001255) se dedujo de la API pública de
# categorías de Coto (api.cotodigital.com.ar/sitios/cdigi/categorias.jsp,
# cacheada por Google) -- no se pudo re-confirmar en vivo, así que si al
# correr el scraper esta categoría da 0 productos o el "total declarado" no
# tiene sentido, avisá para revisar el ID.
CATEGORIAS_SEMILLA = [
    "https://www.coto.com.ar/productos/categorias/catalogo-almacén/catv00001254",
    "https://www.coto.com.ar/productos/categorias/catalogo-frescos/catv00001255",
    "https://www.coto.com.ar/productos/ofertas/todas-las-ofertas",
    "https://www.coto.com.ar/productos/categorias/catalogo-aire-libre/catv00001261",
    "https://www.coto.com.ar/productos/categorias/catalogo-congelados/catv00001296",
    "https://www.coto.com.ar/productos/categorias/catalogo-limpieza/catv00001258",
    "https://www.coto.com.ar/productos/categorias/catalogo-perfumería/catv00001257",
    "https://www.coto.com.ar/productos/categorias/catalogo-electro/catv00001990",
]


def guardar_csv(productos: list[Producto], path: Path):
    if not productos:
        print("No hay productos para guardar.")
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(productos[0]).keys()))
        writer.writeheader()
        for p in productos:
            writer.writerow(asdict(p))
    print(f"-> Guardado {len(productos)} productos en {path}")


def leer_urls_ya_scrapeadas(path: Path) -> set[str]:
    """
    Si el CSV de salida ya existe (de una corrida anterior cortada), lee qué
    URLs ya se scrapearon para no repetirlas al reanudar.
    """
    if not path.exists():
        return set()
    try:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            return {row["url"] for row in reader if row.get("url")}
    except Exception as e:
        print(f"(aviso) no pude leer {path} para reanudar, empiezo de cero: {e}")
        return set()


class EscritorIncremental:
    """
    Escribe cada producto al CSV apenas se scrapea, en vez de esperar a que
    termine toda la corrida. Así, si el proceso se corta a mitad de camino
    (se cierra la consola, se cuelga el navegador, se corta la luz, etc.),
    no perdés lo que ya se scrapeó.

    Si el archivo ya existía (reanudando una corrida anterior), sigue
    agregando filas al final en vez de pisarlo.
    """

    def __init__(self, path: Path, fieldnames: list[str], reanudando: bool = False):
        self.path = path
        self.fieldnames = fieldnames
        modo = "a" if reanudando else "w"
        self._file = open(path, modo, newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._file, fieldnames=fieldnames)
        if not reanudando:
            self._writer.writeheader()
        self._file.flush()
        self.cantidad = 0

    def escribir(self, producto: Producto):
        self._writer.writerow(asdict(producto))
        self._file.flush()  # fuerza a que quede en disco ya, no en buffer
        self.cantidad += 1

    def cerrar(self):
        self._file.close()
        print(f"-> Guardado {self.cantidad} productos nuevos en {self.path}")


def main():
    parser = argparse.ArgumentParser(description="Scraper de productos Coto Digital")
    parser.add_argument("--start-url", help="URL de un producto puntual (modo prueba)")
    parser.add_argument("--categoria-url", help="URL de una categoría/listado para recorrer")
    parser.add_argument(
        "--todas-las-categorias",
        action="store_true",
        help="Recorre todas las categorías semilla (CATEGORIAS_SEMILLA) en una sola corrida",
    )
    parser.add_argument("--max-productos", type=int, default=50)
    parser.add_argument("--out", default="productos_coto.csv")
    args = parser.parse_args()

    if not args.start_url and not args.categoria_url and not args.todas_las_categorias:
        raise SystemExit("Pasá --start-url, --categoria-url o --todas-las-categorias")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=USER_AGENT)

        product_urls: list[str] = []

        categorias_a_recorrer = []
        if args.todas_las_categorias:
            categorias_a_recorrer = CATEGORIAS_SEMILLA
        elif args.categoria_url:
            categorias_a_recorrer = [args.categoria_url]

        for cat_url in categorias_a_recorrer:
            print(f"-> Recolectando URLs de producto desde {cat_url}")
            urls_categoria = collect_product_urls_from_category(page, cat_url, args.max_productos)
            print(f"   {len(urls_categoria)} URLs encontradas")
            product_urls.extend(urls_categoria)
            time.sleep(3)  # respiro entre categorías, para no encadenar tanto tráfico de golpe

        if args.start_url:
            product_urls = [args.start_url] + product_urls

        # sacamos duplicados preservando orden (un producto puede aparecer en
        # más de una categoría, ej. "Aguas" y "Ofertas")
        product_urls = list(dict.fromkeys(product_urls))

        out_path = Path(args.out)
        ya_hechas = leer_urls_ya_scrapeadas(out_path)
        if ya_hechas:
            print(f"-> Reanudando: {len(ya_hechas)} productos ya estaban en {out_path}, se van a saltar")

        pendientes = [u for u in product_urls if u not in ya_hechas][: args.max_productos]
        print(f"-> {len(pendientes)} productos pendientes de scrapear")

        escritor = EscritorIncremental(
            out_path, list(asdict(Producto(url="")).keys()), reanudando=bool(ya_hechas)
        )
        try:
            for i, url in enumerate(pendientes):
                print(f"[{i+1}/{len(pendientes)}] {url}")
                try:
                    producto = scrape_product(page, url)
                    escritor.escribir(producto)
                except Exception as e:
                    print(f"   ERROR: {e}")
                time.sleep(DELAY_SECONDS)
        finally:
            escritor.cerrar()

        browser.close()


if __name__ == "__main__":
    main()