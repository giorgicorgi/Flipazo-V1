"""
scrapers/veredicto.py — ¿Esta oferta sigue siendo una rebaja? La regla de los 30 días.

Por qué existe (9-dic-2026): una auditoría de las 2.647 ofertas vivas encontró 657 que
ya no eran rebajas. Se publicaron bien, pero nadie volvía a mirarlas:

  · Tiendas cuyo «precio antes» es el de catálogo (Foot Locker, Padel Market,
    MediaMarkt, Desigual): venden siempre por debajo. Unas Wilson Rush Pro a 79,95 €
    «antes 140 €» que llevaban 30 de 30 días a 79,95 € y nunca a 140 €.
  · Rebajas reales que se quedaron así (Decathlon, Amazon): a los 30 días a ese precio,
    ese ES su precio.

El verificador solo expiraba si el precio SUBÍA o se agotaba; nunca preguntaba si
seguía siendo rebaja. La regla es la del precio anterior de la normativa (el más bajo
de los 30 días previos): una oferta ha dejado de serlo cuando

  · la vemos a este precio (±5 %) en todas las observaciones de los últimos 30 días,
    con al menos 7, y la primera observación es de hace ≥30 días, y
  · en esos 30 días nunca estuvo a su precio «antes» (≥97 %).

Solo se aplica a lo que tiene historial propio suficiente; sin datos, no se juzga.
Lo usan la revisión diaria de api.py (`revisar_precio_de_siempre`) y el pipeline
para no republicar al mismo precio lo que ya se expiró por esto.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.parse
from datetime import date, datetime, timedelta, timezone

MOTIVO = "precio_de_siempre"
_TD_PROD = re.compile(r"product\((\d+-[^)]+)\)")
_ASIN = re.compile(r"/dp/([A-Z0-9]{10})")


def _serie_ph(con, tienda: str, claves: list, desde: str, hasta: str) -> list:
    for k in claves:
        if not k:
            continue
        filas = con.execute(
            "SELECT fecha, precio FROM price_history WHERE asin = ? AND tienda = ? AND fecha >= ? AND fecha < ?",
            (k, tienda, desde, hasta)).fetchall()
        if filas:
            return filas
    return []


def serie(con: sqlite3.Connection, tienda: str, url: str, hist_pid: str = "",
          dias: int = 120) -> list:
    """[(fecha, precio)] de nuestro historial para este producto (sin hoy)."""
    hoy = datetime.now(timezone.utc).date()
    desde, hasta = (hoy - timedelta(days=dias)).isoformat(), hoy.isoformat()
    url = url or ""
    if tienda == "Amazon":
        m = _ASIN.search(url)
        return _serie_ph(con, "Amazon", [m.group(1)], desde, hasta) if m else []
    if tienda == "Decathlon":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        pca = (q.get("pca") or [""])[0].split("|")[0]
        if not pca:
            return []
        return con.execute("SELECT fecha, precio FROM decathlon_precios WHERE model_id = ? AND fecha >= ? AND fecha < ?",
                           (pca, desde, hasta)).fetchall()
    if tienda == "Desigual":
        # Un enlace por talla: el modelo+color son los 12 primeros caracteres del id
        m = re.search(r"product\((256429-[^)]+)\)", url)
        if not m:
            return []
        return con.execute(
            "SELECT fecha, MIN(precio) FROM price_history WHERE tienda = 'Desigual' AND fecha >= ? AND fecha < ? "
            "AND asin LIKE ? GROUP BY fecha", (desde, hasta, f"%product({m.group(1)[:19]}%")).fetchall()
    claves = [hist_pid, url]
    m = _TD_PROD.search(url)
    if m:
        claves.append(m.group(1))
    for u in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("url", []):
        claves += [u, re.sub(r"([?&])utm_campaign=[^&]*&?", r"\1", u).rstrip("?&")]
    return _serie_ph(con, tienda, claves, desde, hasta)


def es_precio_de_siempre(puntos: list, precio: float, precio_antes: float):
    """True si ya no es rebaja (regla de los 30 días), False si lo sigue siendo o no
    hay datos para decirlo. Devuelve también un texto con el porqué."""
    if not precio or precio <= 0:
        return False, ""
    hoy = datetime.now(timezone.utc).date()
    h30 = (hoy - timedelta(days=30)).isoformat()
    validos = [(f, p) for f, p in puntos if p and p > 0]
    ult30 = [p for f, p in validos if f >= h30]
    if len(ult30) < 7:
        return False, ""
    primera = min(f for f, _ in validos)
    if (hoy - date.fromisoformat(primera)).days < 30:
        return False, ""
    if not all(abs(p - precio) / precio <= 0.05 for p in ult30):
        return False, ""
    if precio_antes and any(p >= precio_antes * 0.97 for p in ult30):
        return False, ""
    return True, f"{len(ult30)} veces a ~{precio:.2f} € en 30 días y nunca a {precio_antes:.2f} €"


def revisar_precio_de_siempre(con: sqlite3.Connection, limite: int | None = None,
                              aplicar: bool = True) -> dict:
    """Expira las ofertas vivas que ya no son rebaja (motivo `precio_de_siempre`).
    No borra nada: quedan como «Oferta expirada» en la web."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(deals_publicados)")}
    if "expirado_motivo" not in cols:
        con.execute("ALTER TABLE deals_publicados ADD COLUMN expirado_motivo TEXT")
    filas = con.execute(
        "SELECT deal_id, tienda, precio, precio_original, url_afiliado, COALESCE(hist_pid,'') "
        "FROM deals_publicados WHERE COALESCE(expirado,0) = 0 AND precio > 0").fetchall()
    cuenta = {"revisadas": 0, "expiradas": 0, "por_tienda": {}}
    ids = []
    for deal_id, tienda, precio, po, url, hp in filas[:limite] if limite else filas:
        cuenta["revisadas"] += 1
        si, _ = es_precio_de_siempre(serie(con, tienda, url, hp), precio, po or 0)
        if si:
            ids.append(deal_id)
            cuenta["expiradas"] += 1
            cuenta["por_tienda"][tienda] = cuenta["por_tienda"].get(tienda, 0) + 1
    if aplicar and ids:
        for i in range(0, len(ids), 200):
            lote = ids[i:i + 200]
            con.execute(f"UPDATE deals_publicados SET expirado = 1, expirado_motivo = ? "
                        f"WHERE deal_id IN ({','.join('?' * len(lote))}) AND COALESCE(expirado,0) = 0",
                        (MOTIVO, *lote))
        con.commit()
    cuenta["ids"] = ids
    return cuenta
