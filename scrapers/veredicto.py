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

CORREGIDO esa misma tarde: de las 657, 547 seguían rebajadas EN SU TIENDA (palas Siux en
Padel Market a 199 € «antes 349,95 €», la lavadora Haier de MediaMarkt…). Decisión del
usuario: si la tienda que lo vende dice que es una oferta, ES una oferta, diga lo que diga
nuestro historial. Desde entonces hay dos jueces y cada oferta tiene uno solo:

  · «antes» calculado por NOSOTROS (Decathlon, ToysRus, tiendas en modo histórico,
    `hist_pid`): la tienda no anuncia nada, así que juzga nuestro historial → regla de
    los 30 días (`revisar_precio_de_siempre`).
  · «antes» que anuncia la TIENDA (Padel Market, Foot Locker, MediaMarkt, Desigual,
    Esdemarca…): juzga la tienda. Cada día se mira en la foto del feed (archivo/) si
    sigue anunciando la rebaja (`revisar_rebaja_de_tienda`): si ya no la anuncia o baja
    del −40 %, expira; si cambió su «antes», se pone el suyo. Nuestro historial aquí solo
    sirve para lo positivo (la etiqueta de precio mínimo), nunca para negarla.
  · Amazon: su tachado es de la tienda, pero no hay feed que lo diga cada día → no se
    expira por ninguna de las dos (siguen los verificadores de precio de api.py).
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import re
import sqlite3
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

MOTIVO = "precio_de_siempre"
MOTIVO_TIENDA = "tienda_sin_rebaja"
_ARCHIVO = Path(__file__).resolve().parent.parent / "archivo"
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


def _tiendas_antes_propio() -> set:
    """Tiendas cuyo «antes» sale de NUESTRO historial: la tienda no anuncia rebaja."""
    s = {"Decathlon", "ToysRus"}
    try:
        from scrapers.awin_feed import _SOLO_HISTORICO
        s |= set(_SOLO_HISTORICO)
    except Exception:
        pass
    try:
        from scrapers.tradedoubler_feed import _FEEDS_HISTORIAL
        s |= {f["tienda"] for f in _FEEDS_HISTORIAL}
    except Exception:
        pass
    return s


def antes_es_nuestro(tienda: str, hist_pid: str, propias: set | None = None) -> bool:
    return bool(hist_pid) or tienda in (propias if propias is not None else _tiendas_antes_propio())


def revisar_precio_de_siempre(con: sqlite3.Connection, limite: int | None = None,
                              aplicar: bool = True) -> dict:
    """Expira las ofertas vivas que ya no son rebaja (motivo `precio_de_siempre`), SOLO
    entre las que tienen el «antes» calculado por nosotros. Las que anuncia la tienda las
    juzga la tienda (`revisar_rebaja_de_tienda`).
    No borra nada: quedan como «Oferta expirada» en la web."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(deals_publicados)")}
    if "expirado_motivo" not in cols:
        con.execute("ALTER TABLE deals_publicados ADD COLUMN expirado_motivo TEXT")
    filas = con.execute(
        "SELECT deal_id, tienda, precio, precio_original, url_afiliado, COALESCE(hist_pid,'') "
        "FROM deals_publicados WHERE COALESCE(expirado,0) = 0 AND precio > 0").fetchall()
    propias = _tiendas_antes_propio()
    filas = [f for f in filas if antes_es_nuestro(f[1], f[5], propias)]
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


# ── Juez: la tienda ──────────────────────────────────────────────────────────
# De dónde sale hoy el «antes» que anuncia la propia tienda. Una tienda que no esté aquí
# (Amazon, o una nueva) no se juzga: sin veredicto, la oferta sigue como estaba.
TIENDA_MANDA = {
    "Padel Market": "awin",          # product_price_old del feed AWIN
    "Foot Locker":  "awin",
    "MediaMarkt":   "24915",         # strike_price del feed TD
    "Desigual":     "256429",        # feed invertido: precio = normal, «sale price» = rebajado
    "Tiendanimal":  "50625",         # feed invertido: «sale_price»
    "Lidl":         "37926",         # previousPrice
    "Toni Pons":    "118025",        # PreviousPRICE
    "Esdemarca":    "116972",        # PreviousPRICE (enlace con url=, se cruza por el catálogo)
}
_TD_INVERTIDOS = {"256429": "sale price", "50625": "sale_price"}   # = api._TD_FEEDS_INVERTIDOS
_TD_CAMPOS_ANTES = ("previousprice", "strike_price")                # = _filtrar_esdemarca / TD
_TD_FAMILIA = {"256429": 12}     # Desigual: un enlace por talla; vale cualquier talla del modelo+color


def _num(v) -> float:
    try:
        return float(str(v).replace("EUR", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return 0.0


def _foto(rel: str, max_dias: int = 1) -> Path | None:
    """La foto más reciente de archivo/precios/<rel>, si es de hoy o de ayer."""
    fs = sorted((_ARCHIVO / "precios" / rel).glob("*/*.csv.gz"), key=lambda f: (f.name[:10], ".parcial" not in f.name))
    if not fs:
        return None
    try:
        dia = date.fromisoformat(fs[-1].name[:10])
    except ValueError:
        return None
    return fs[-1] if (datetime.now(timezone.utc).date() - dia).days <= max_dias else None


def _filas(ruta: Path):
    with gzip.open(ruta, "rt", encoding="utf-8", newline="") as fh:
        yield from csv.DictReader(fh)


def _clave_url(u: str) -> str:
    m = re.search(r"-(\d{5,})\.html", u or "")
    return m.group(1) if m else (u or "").split("?")[0]


def _td_rebaja(fid: str, fila: dict) -> tuple[float, float, bool]:
    """(precio de hoy, «antes» que anuncia la tienda, en stock) de una fila de la foto TD."""
    precio = _num(fila.get("precio"))
    try:
        campos = {k.lower(): v for k, v in json.loads(fila.get("precios_feed") or "{}").items()}
    except ValueError:
        campos = {}
    if fid in _TD_INVERTIDOS:
        rebajado = _num(campos.get(_TD_INVERTIDOS[fid]))
        actual, antes = (rebajado, precio) if 0 < rebajado < precio else (precio, precio)
    else:
        actual = precio
        antes = next((_num(campos[c]) for c in _TD_CAMPOS_ANTES if _num(campos.get(c))), 0.0)
    disp = (fila.get("disponibilidad") or "").lower()
    return actual, antes, not ("out" in disp or "agotad" in disp)


def rebaja_de_tienda(deals: list) -> dict:
    """{deal_id: (precio, antes, en_stock)} según la foto de HOY (o ayer) del feed de cada
    tienda. `deals` = [(deal_id, tienda, url_afiliado)]. Lo que no se encuentra no sale."""
    por_fuente: dict = {}
    for d in deals:
        f = TIENDA_MANDA.get(d[1])
        if f:
            por_fuente.setdefault(f, []).append(d)
    out: dict = {}
    # AWIN: por aw_product_id (el p= del enlace pclick)
    if "awin" in por_fuente and (ruta := _foto("awin")):
        quiero = {}
        for deal_id, tienda, url in por_fuente["awin"]:
            m = re.search(r"[?&]p=(\d+)", url or "")
            if m:
                quiero.setdefault(m.group(1), []).append(deal_id)
        for r in _filas(ruta):
            for deal_id in quiero.get(r.get("aw_id") or "", ()):
                out[deal_id] = (_num(r.get("precio")), _num(r.get("precio_antes")),
                                (r.get("en_stock") or "1").strip().lower() not in ("0", "false", "no"))
    # Tradedoubler: por product(fid-pid) del enlace; Esdemarca, por su URL vía el catálogo
    for fid, lista in por_fuente.items():
        if fid == "awin" or not (ruta := _foto(f"td/{fid}")):
            continue
        quiero: dict = {}
        if fid == "116972":
            numero = {}
            for deal_id, _t, url in lista:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(url or "").query)
                n = _clave_url(urllib.parse.unquote((q.get("url") or [""])[0]))
                if n:
                    numero.setdefault(n, []).append(deal_id)
            for cat in sorted((_ARCHIVO / "catalogo" / "td" / fid).glob("*.csv.gz"))[-2:]:
                for r in _filas(cat):
                    m = re.search(r"url\(([^)]+)\)", r.get("url") or "")
                    n = _clave_url(urllib.parse.unquote(m.group(1))) if m else ""
                    if n in numero:
                        quiero[r["pid"]] = numero[n]
        else:
            for deal_id, _t, url in lista:
                m = re.search(rf"product\({fid}-([^)]+)\)", url or "")
                if m:
                    quiero.setdefault(m.group(1)[:_TD_FAMILIA[fid]] if fid in _TD_FAMILIA else m.group(1), []).append(deal_id)
        n_fam = _TD_FAMILIA.get(fid)
        for r in _filas(ruta):
            pid = r.get("pid") or ""
            ids = quiero.get(pid[:n_fam] if n_fam else pid)
            if not ids:
                continue
            actual, antes, stock = _td_rebaja(fid, r)
            for deal_id in ids:
                if n_fam and deal_id in out:
                    # Desigual: vale la talla en stock con más rebaja
                    pa, aa, sa = out[deal_id]
                    if (sa and not stock) or (sa == stock and (1 - pa / aa if aa else 0) >= (1 - actual / antes if antes else 0)):
                        continue
                out[deal_id] = (actual, antes, stock)
    return out


def revisar_rebaja_de_tienda(con: sqlite3.Connection, aplicar: bool = True) -> dict:
    """Para las ofertas cuyo «antes» lo anuncia la tienda: ¿lo sigue anunciando hoy?
      · ya no lo rebaja (o baja del −40 %; −30 % si se publicó como gran electrodoméstico)
        → expirada, motivo `tienda_sin_rebaja`;
      · lo rebaja pero con otro «antes» → se pone el de la tienda (si el precio coincide).
    Agotados y precios los llevan los verificadores de api.py; aquí solo el «antes»."""
    propias = _tiendas_antes_propio()
    filas = [f for f in con.execute(
        "SELECT deal_id, tienda, url_afiliado, precio, precio_original, COALESCE(hist_pid,'') "
        "FROM deals_publicados WHERE COALESCE(expirado,0) = 0 AND precio > 0").fetchall()
        if f[1] in TIENDA_MANDA and not antes_es_nuestro(f[1], f[5], propias)]
    hoy = rebaja_de_tienda([(f[0], f[1], f[2]) for f in filas])
    cuenta = {"revisadas": len(filas), "encontradas": len(hoy), "expiradas": 0, "antes_corregido": 0,
              "por_tienda": {}, "ejemplos": []}
    expirar, corregir = [], []
    for deal_id, tienda, url, precio, po, _hp in filas:
        if deal_id not in hoy:
            continue
        p, a, stock = hoy[deal_id]
        if not stock or p <= 0:
            continue
        d = (1 - p / a) * 100 if a > p else 0.0
        publicado = (1 - precio / po) * 100 if po and po > precio else 0.0
        umbral = 30 if 0 < publicado < 39.5 else 40
        if d < umbral:
            expirar.append(deal_id)
            cuenta["por_tienda"][tienda] = cuenta["por_tienda"].get(tienda, 0) + 1
            if len(cuenta["ejemplos"]) < 12:
                cuenta["ejemplos"].append(f"{tienda}: nuestro {precio:.2f}/{po or 0:.2f} · tienda {p:.2f}/{a:.2f}")
        elif po and abs(a - po) / po > 0.02 and abs(p - precio) / precio <= 0.02:
            corregir.append((a, a, deal_id))
    cuenta["expiradas"], cuenta["antes_corregido"] = len(expirar), len(corregir)
    if aplicar:
        for i in range(0, len(expirar), 200):
            lote = expirar[i:i + 200]
            con.execute(f"UPDATE deals_publicados SET expirado = 1, expirado_motivo = ? "
                        f"WHERE deal_id IN ({','.join('?' * len(lote))}) AND COALESCE(expirado,0) = 0",
                        (MOTIVO_TIENDA, *lote))
        con.executemany("UPDATE deals_publicados SET precio_original = ?, "
                        "descuento_pct = CAST(ROUND((1 - precio / ?) * 100) AS INTEGER) WHERE deal_id = ?", corregir)
        con.commit()
    cuenta["ids"] = expirar
    return cuenta
