"""
scripts/logos_tiendas.py — Logos de tienda para las tarjetas de oferta.

Lee los originales de "Logos Tiendas/" (PNG o SVG, como vengan) y escribe en logos/
un PNG por tienda con SUS colores (las marcas piden no cambiarlos), sin el relleno de
alrededor, recortado al borde y a 64 px de alto. La uniformidad la dan la pastilla
blanca común y el mismo peso visual (área parecida), no un color único.
(Del 9 al 10-dic-2026 fueron máscaras de un solo color; se descartó por eso.)

Al terminar imprime el mapa para `_LOGOS_TIENDA` en index.html
([archivo, ancho/alto, ajuste]).

Para añadir una tienda: deja su logo en "Logos Tiendas/", añade una línea a LOGOS con
el nombre EXACTO de la tienda en la BD (deals_publicados.tienda) y el modo:
  color    el logo tal cual sobre transparente (Amazon, MediaMarkt, El Corte Inglés…)
  sin_fondo  se quita el fondo liso que lo rodea y se dejan sus colores (Padel Market)
  letras   logo claro sobre un recuadro: se queda el dibujo en el color de la marca
           (`tinta`), que es su versión oficial en positivo (Foot Locker, Decathlon)
  recuadro el recuadro ES el logo: se recorta alrededor del dibujo dejando un margen
           del propio fondo (Esdemarca)
y, si hace falta, `solo_abajo` (quedarse con la palabra de debajo del símbolo) o `ajuste`
(un logo muy pesado se encoge un poco).

    venv/bin/python scripts/logos_tiendas.py
"""
from __future__ import annotations

import asyncio
import base64
import math
import pathlib
import tempfile

from PIL import Image

RAIZ = pathlib.Path(__file__).resolve().parent.parent
ORIGEN = RAIZ / "Logos Tiendas"
DESTINO = RAIZ / "logos"
ALTO = 64
TINTA = (17, 24, 39)

LOGOS = {
    "Adidas":        {"archivo": "Adidas_2022_logo.svg", "modo": "color", "slug": "adidas"},
    "Amazon":        {"archivo": "Amazon_logo.svg", "modo": "color", "slug": "amazon"},
    "Desigual":      {"archivo": "Desigual_logo_2022.svg", "modo": "color", "slug": "desigual"},
    "Esdemarca":     {"archivo": "Esdemarca_logo.png", "modo": "recuadro", "slug": "esdemarca", "ajuste": 0.85},
    "Foot Locker":   {"archivo": "Foot_Locker_2020_Wordmark_Logo.svg", "modo": "letras", "tinta": (0, 0, 0), "slug": "footlocker", "ajuste": 0.95},
    "ElCorteIngles": {"archivo": "Logo_Corte_Inglés.svg", "modo": "color", "slug": "elcorteingles", "ajuste": 1.1},
    "MediaMarkt":    {"archivo": "Media_Markt_logo.svg", "modo": "color", "slug": "mediamarkt"},
    "Padel Market":  {"archivo": "Padelmarket.png", "modo": "sin_fondo", "slug": "padelmarket"},
    "Decathlon":     {"archivo": "decathlon.png", "modo": "letras", "tinta": (54, 67, 186), "slug": "decathlon", "solo_abajo": True},
    "Carrefour":     {"archivo": "Carrefour_Groupe.svg", "modo": "color", "slug": "carrefour"},
}


async def _svg_a_png(svg: pathlib.Path, salida: pathlib.Path) -> None:
    from playwright.async_api import async_playwright
    datos = base64.b64encode(svg.read_bytes()).decode()
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 2000, "height": 800})
        await pg.set_content(f'<body style="margin:0;background:transparent"><img id="i" '
                             f'src="data:image/svg+xml;base64,{datos}" style="height:400px;display:block"></body>')
        await pg.wait_for_function("document.getElementById('i').complete")
        await pg.locator("#i").screenshot(path=str(salida), omit_background=True)
        await b.close()


def _abrir(ruta: pathlib.Path) -> Image.Image:
    if ruta.suffix.lower() == ".svg":
        tmp = pathlib.Path(tempfile.mkdtemp()) / (ruta.stem + ".png")
        asyncio.run(_svg_a_png(ruta, tmp))
        ruta = tmp
    return Image.open(ruta).convert("RGBA")


def _alfa(im: Image.Image, modo: str) -> Image.Image:
    """Lo que es dibujo (255) y lo que es fondo (0), según el modo."""
    if modo == "color":
        return im.getchannel("A")
    return _mascara(im, "fondo")


def _mascara(im: Image.Image, modo: str) -> Image.Image:
    w, h = im.size
    px = im.load()
    m = Image.new("L", (w, h))
    mp = m.load()
    fondo = px[2, 2]
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if modo == "alpha":
                v = a / 255
            elif modo == "fondo":
                d = math.sqrt((r - fondo[0]) ** 2 + (g - fondo[1]) ** 2 + (b - fondo[2]) ** 2)
                v = min(1, max(0, (d - 40) / 100))
            else:  # relleno: lo opaco que no es blanco
                lum = 0.299 * r + 0.587 * g + 0.114 * b
                v = (a / 255) * (1 - min(1, max(0, (lum - 150) / 80)))
            mp[x, y] = int(v * 255)
    return m


def _solo_abajo(m: Image.Image) -> Image.Image:
    """La franja de abajo, separada del símbolo por la mayor banda de filas vacías."""
    w, h = m.size
    ocupadas = [y for y in range(h) if sum(m.crop((0, y, w, y + 1)).getdata()) > 255 * 3]
    huecos = [(a, b) for a, b in zip(ocupadas, ocupadas[1:]) if b - a > 8]
    if not huecos:
        return m
    corte = max(huecos, key=lambda t: t[1] - t[0])[1]
    return m.crop((0, max(0, corte - 2), w, h))


def main() -> None:
    DESTINO.mkdir(exist_ok=True)
    filas = []
    for tienda, c in LOGOS.items():
        im = _abrir(ORIGEN / c["archivo"])
        modo = c["modo"]
        a = _alfa(im, modo)
        if c.get("solo_abajo"):
            a = _solo_abajo(a)
            im = im.crop((0, im.size[1] - a.size[1], im.size[0], im.size[1]))
        caja = a.point(lambda v: 255 if v > 12 else 0).getbbox()
        if modo == "recuadro":
            # margen del propio fondo alrededor del dibujo: el 18 % del alto
            m = round((caja[3] - caja[1]) * 0.18)
            caja = (max(0, caja[0] - m), max(0, caja[1] - m), min(im.size[0], caja[2] + m), min(im.size[1], caja[3] + m))
            out = im.crop(caja).convert("RGBA")
        else:
            im, a = im.crop(caja), a.crop(caja)
            if modo == "letras":
                out = Image.new("RGBA", im.size, tuple(c["tinta"]) + (255,))
            else:
                out = im.copy()
            out.putalpha(a)
        ancho = max(1, round(out.size[0] * ALTO / out.size[1]))
        out = out.resize((ancho, ALTO), Image.LANCZOS)
        out.save(DESTINO / f"{c['slug']}.png", optimize=True)
        ratio = round(ancho / ALTO, 2)
        ajuste = f", {c['ajuste']}" if c.get("ajuste") else ""
        filas.append(f'    "{tienda}": ["{c["slug"]}", {ratio}{ajuste}]')
        print(f"✓ logos/{c['slug']}.png  ({ancho}×{ALTO})")
    print("\nconst _LOGOS_TIENDA = {\n" + ",\n".join(filas) + "\n};")


if __name__ == "__main__":
    main()
