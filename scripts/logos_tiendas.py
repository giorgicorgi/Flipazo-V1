"""
scripts/logos_tiendas.py — Logos de tienda de un solo color para las tarjetas de oferta.

Lee los originales de "Logos Tiendas/" (PNG o SVG, como vengan) y escribe en logos/
una máscara PNG por tienda: el dibujo de la marca sin su fondo, recortado al borde y a
64 px de alto. El color no va en el archivo: lo pone el CSS (`.logo-tienda`, con
mask-image), así que todos salen con la misma tinta y en modo oscuro se aclaran solos.

Al terminar imprime el mapa para `_LOGOS_TIENDA` en index.html
([archivo, ancho/alto, ajuste]).

Para añadir una tienda: deja su logo en "Logos Tiendas/", añade una línea a LOGOS con
el nombre EXACTO de la tienda en la BD (deals_publicados.tienda) y el modo:
  alpha   el dibujo ya está sobre transparente (Amazon, MediaMarkt…)
  fondo   se quita el color de fondo, el de la esquina (Foot Locker, Decathlon…)
  relleno el dibujo opaco menos lo blanco: banderín con el texto calado (El Corte Inglés)
y, si hace falta, `solo_abajo` (quedarse con la palabra de debajo del símbolo) o `ajuste`
(un logo muy pesado, como ESD, se encoge un poco).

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
    "Adidas":        {"archivo": "Adidas_2022_logo.svg", "modo": "alpha", "slug": "adidas"},
    "Amazon":        {"archivo": "Amazon_logo.svg", "modo": "alpha", "slug": "amazon"},
    "Desigual":      {"archivo": "Desigual_logo_2022.svg", "modo": "alpha", "slug": "desigual"},
    "Esdemarca":     {"archivo": "Esdemarca_logo.png", "modo": "fondo", "slug": "esdemarca", "ajuste": 0.78},
    "Foot Locker":   {"archivo": "Foot_Locker_2020_Wordmark_Logo.svg", "modo": "fondo", "slug": "footlocker", "ajuste": 0.95},
    "ElCorteIngles": {"archivo": "Logo_Corte_Inglés.svg", "modo": "relleno", "slug": "elcorteingles"},
    "MediaMarkt":    {"archivo": "Media_Markt_logo.svg", "modo": "alpha", "slug": "mediamarkt"},
    "Padel Market":  {"archivo": "Padelmarket.png", "modo": "fondo", "slug": "padelmarket"},
    "Decathlon":     {"archivo": "decathlon.png", "modo": "fondo", "slug": "decathlon", "solo_abajo": True},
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
        m = _mascara(_abrir(ORIGEN / c["archivo"]), c["modo"])
        if c.get("solo_abajo"):
            m = _solo_abajo(m)
        m = m.crop(m.point(lambda v: 255 if v > 12 else 0).getbbox())
        ancho = max(1, round(m.size[0] * ALTO / m.size[1]))
        m = m.resize((ancho, ALTO), Image.LANCZOS)
        out = Image.new("RGBA", m.size, TINTA + (255,))
        out.putalpha(m)
        out.save(DESTINO / f"{c['slug']}.png", optimize=True)
        ratio = round(ancho / ALTO, 2)
        ajuste = f", {c['ajuste']}" if c.get("ajuste") else ""
        filas.append(f'    "{tienda}": ["{c["slug"]}", {ratio}{ajuste}]')
        print(f"✓ logos/{c['slug']}.png  ({ancho}×{ALTO})")
    print("\nconst _LOGOS_TIENDA = {\n" + ",\n".join(filas) + "\n};")


if __name__ == "__main__":
    main()
