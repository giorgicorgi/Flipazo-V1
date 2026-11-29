#!/usr/bin/env python3
"""
scripts/historias/build.py — Páginas de las historias que terminan en la web.

    python3 scripts/historias/build.py

Lee `scripts/historias/<slug>.json` (el hilo tal como sale en Threads + los
bloques que solo están en la web) y genera `historia/<slug>.html` a partir de
`historia.html`, con dos cosas que la plantilla genérica no puede tener:

  · Su propia vista previa (og:title / og:description). Es la tarjeta que Threads
    enseña bajo el post del enlace: decide si alguien pulsa o no.
  · El contenido dentro del HTML. El final no depende de que la API responda, y
    está listo antes de que salga el hilo (el enlace se publica a la vez que él).

Cualquier otra historia publicada se lee en /historia/<slug> con la plantilla
genérica, que la pide a /api/historias/<slug> (vercel.json la reescribe).

Los .json viven en scripts/ a propósito: .vercelignore excluye scripts/, así que
el final solo se publica dentro de su página.
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
FUENTES = Path(__file__).resolve().parent
SITE = "https://www.flipazo.es"


def construir(src: Path) -> str:
    d = json.loads(src.read_text(encoding="utf-8"))
    slug = d["slug"]
    assert re.fullmatch(r"[a-z0-9-]{2,40}", slug), slug
    assert src.stem == slug, f"{src.name}: el nombre del archivo debe ser el slug"
    e = lambda s: html.escape(s, quote=True)
    url = f"{SITE}/historia/{slug}"
    meta = "\n  ".join([
        f"<title>{e(d['og_titulo'])} — Flipazo</title>",
        f'<meta name="description" content="{e(d["og_descripcion"])}" />',
        f'<meta property="og:title" content="{e(d["og_titulo"])}" />',
        f'<meta property="og:description" content="{e(d["og_descripcion"])}" />',
        f'<meta property="og:url" content="{url}" />',
        f'<link rel="canonical" href="{url}" />',
    ])
    plantilla = (RAIZ / "historia.html").read_text(encoding="utf-8")
    pagina, n = re.subn(r"<!--META-->.*?<!--/META-->", meta, plantilla, flags=re.S)
    assert n == 1, "falta el bloque <!--META--> en historia.html"
    datos = json.dumps(d, ensure_ascii=False).replace("</", "<\\/")
    assert pagina.count("<!--DATA-->") == 1
    pagina = pagina.replace("<!--DATA-->",
                            f'<script id="historia-data" type="application/json">{datos}</script>')
    destino = RAIZ / "historia" / f"{slug}.html"
    destino.parent.mkdir(exist_ok=True)
    destino.write_text(pagina, encoding="utf-8")
    return slug


if __name__ == "__main__":
    for f in sorted(FUENTES.glob("*.json")):
        print(f"✓ historia/{construir(f)}.html")
