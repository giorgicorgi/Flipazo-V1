"""
scrapers/vivas.py — Prueba de vida de las ofertas PUBLICADAS, sacada de los feeds.

El 3-dic-2026, de 13.125 ofertas vivas, 9.400 de Esdemarca y cientos de Foot Locker,
Padel Market y Decathlon no tenían NINGUNA comprobación de que siguieran existiendo: el
verificador de api.py solo sabía leer los feeds de Tradedoubler con enlace product(...) y
el histórico de precios. El asistente "¿Qué regalar?" recomendaba ofertas agotadas.

Los feeds que el pipeline ya descarga cada día sí lo saben. Al procesarlos se deja aquí
un índice PEQUEÑO, solo con las ofertas que tenemos publicadas y vivas:

    clave de la oferta → precio de hoy  (0 = en el feed pero agotada)

    awin       clave: p= del enlace pclick de AWIN (= aw_product_id)
    esdemarca  clave: número del producto en su URL (va en el url= del enlace de Tradedoubler)

api.py lo lee para confirmar ofertas y, en el asistente de regalos y el banner de
Navidad, enseñar solo lo confirmado. Que una oferta NO esté en el índice no la expira
(queda sin confirmar); con 0 —agotada, o publicada y ya fuera de un feed que llegó
entero— sí.
"""
import gzip
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.parse
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
DIR = APP / "cache" / "vivas"
DB = APP / "flipazo_deals.db"


def clave_awin(url: str) -> str:
    m = re.search(r"[?&]p=(\d+)", url or "")
    return m.group(1) if m else ""


def clave_url(url_producto: str) -> str:
    """Identificador de un producto por su URL: el número final ("…-3249827.html"), que
    no cambia aunque cambie el texto de la URL; si no lo hay, la URL sin parámetros."""
    m = re.search(r"-(\d{5,})\.html", url_producto or "")
    return m.group(1) if m else (url_producto or "").split("?")[0]


def clave_esdemarca(url: str) -> str:
    """Clave del producto dentro de clk.tradedoubler.com/click?...&url=<producto>."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url or "").query)
        return clave_url(urllib.parse.unquote(q.get("url", [""])[0]))
    except Exception:
        return ""


def publicadas(tienda_sql: str, url_like: str) -> list[str]:
    """Enlaces de las ofertas vivas que cumplen `tienda LIKE ?` y `url LIKE ?`."""
    try:
        with sqlite3.connect(DB) as con:
            return [r[0] for r in con.execute(
                "SELECT url_afiliado FROM deals_publicados WHERE COALESCE(expirado,0)=0 "
                "AND tienda LIKE ? AND url_afiliado LIKE ?", (tienda_sql, url_like))]
    except Exception as e:
        print(f"   ⚠️  vivas: no se pudieron leer las ofertas publicadas: {e}")
        return []


def guardar(nombre: str, indice: dict) -> None:
    if not indice:
        return
    tmp = None
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=DIR, prefix=f".{nombre}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb") as gz:
            gz.write(json.dumps(indice).encode("utf-8"))
        os.chmod(tmp, 0o664)
        os.replace(tmp, DIR / f"{nombre}.json.gz")
        print(f"   🫀 Prueba de vida {nombre}: {len(indice)} ofertas publicadas "
              f"({sum(1 for v in indice.values() if v)} con precio, {sum(1 for v in indice.values() if not v)} agotadas)")
    except Exception as e:
        print(f"   ⚠️  vivas: no se pudo guardar {nombre}: {e}")
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


_leidos: dict = {}       # nombre → (mtime, índice)


def leer(nombre: str, max_horas: float):
    """(índice, edad_en_horas) si hay uno de menos de max_horas; si no, ({}, None)."""
    ruta = DIR / f"{nombre}.json.gz"
    try:
        mtime = ruta.stat().st_mtime
    except OSError:
        return {}, None
    edad = (time.time() - mtime) / 3600
    if edad > max_horas:
        return {}, None
    hit = _leidos.get(nombre)
    if not hit or hit[0] != mtime:
        try:
            with gzip.open(ruta, "rb") as gz:
                _leidos[nombre] = (mtime, json.loads(gz.read().decode("utf-8")))
        except Exception as e:
            print(f"⚠️  vivas: índice ilegible {nombre}: {e}")
            return {}, None
    return _leidos[nombre][1], edad
