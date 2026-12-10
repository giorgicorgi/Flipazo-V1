"""
analytics/metricas.py — Clics, visitas y ventas, separando personas, bots y nosotros.

Por qué existe (7-dic-2026): AWIN pagó dos ventas de Carrefour (506,99 €) que nadie
sabía de dónde venían. Carrefour nunca había tenido una oferta publicada: los clics
salían de la franja de cupones de la portada y de las páginas /precio, que enlazaban
directo a la tienda sin pasar por nuestro contador. Solo contábamos los clics a
ofertas. Desde entonces:

  · Todo clic que sale de Flipazo hacia una tienda se registra en `clicks` con
    QUÉ es (tipo: oferta, cupón, precio vigilado, enlace externo), DÓNDE estaba
    (lugar: "home:js-grid", "home:js-nav", "cupones", "precio.cta"…), por qué
    CANAL (web, telegram, threads…), de dónde había LLEGADO esa visita (origen:
    google, threads, directo…) y su sesión.
  · Cada página vista se registra en `visitas` (sin cookies: id de sesión en
    sessionStorage) para saber por dónde entra la gente y cuánta acaba pinchando.
  · Las ventas de AWIN se importan de su API (`conversiones`), con la etiqueta del
    clic que las trajo (affiliate/link_builder.etiquetar).

Persona, bot o prueba se decide AL LEER, no al guardar: si mañana se mejora una
regla, se aplica también a todo el histórico. Lo único que se guarda al registrar
es si había una sesión de admin abierta (`admin`), porque eso no se puede saber
después. Las IP desde las que se usa el panel quedan en `ips_test`: sus clics son
pruebas nuestras (con margen de una semana, porque la IP de casa cambia).
"""
from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Madrid")
except Exception:                      # pragma: no cover
    TZ = timezone(timedelta(hours=1))

from analytics.bots import motivo_bot

# ── Esquema ──────────────────────────────────────────────────────────────────

_COLS_CLICKS = {
    "user_agent": "TEXT",
    "tipo": "TEXT",          # oferta | cupon | precio | externo | bio | historia
    "tienda": "TEXT",
    "lugar": "TEXT",         # "pagina:zona" donde estaba el enlace
    "origen": "TEXT",        # de dónde llegó la visita (google, threads, directo…)
    "sesion": "TEXT",
    "ref": "TEXT",           # id del cupón, slug del precio vigilado, host externo
    "etiqueta": "TEXT",      # lo que se mandó a la red (canal.lugar)
    "admin": "INTEGER DEFAULT 0",
}


# Plazo de la política de privacidad (10-dic-2026): pasados 12 meses, de cada visita y
# cada clic se borran la IP, el navegador y el id de sesión; queda solo el recuento
# (fecha, página, tienda, lugar). Si se cambia aquí, cambiarlo también en /privacidad.
MESES_DATOS_TECNICOS = 12


def anonimizar_antiguos(con: sqlite3.Connection, meses: int = MESES_DATOS_TECNICOS) -> dict:
    corte = (datetime.now(timezone.utc) - timedelta(days=round(meses * 30.44))).isoformat()
    n = {}
    n["clicks"] = con.execute(
        "UPDATE clicks SET ip = NULL, user_agent = '', sesion = NULL "
        "WHERE ts < ? AND (ip IS NOT NULL OR COALESCE(user_agent,'') != '' OR sesion IS NOT NULL)", (corte,)).rowcount
    n["visitas"] = con.execute(
        "UPDATE visitas SET ip = NULL, user_agent = NULL, sesion = NULL, referer = NULL "
        "WHERE ts < ? AND (ip IS NOT NULL OR user_agent IS NOT NULL OR sesion IS NOT NULL OR referer IS NOT NULL)", (corte,)).rowcount
    try:
        n["ip_geo"] = con.execute("DELETE FROM ip_geo WHERE ts < ?", (corte,)).rowcount
    except sqlite3.OperationalError:
        n["ip_geo"] = 0          # tabla aún no creada
    con.commit()
    return n


def asegurar_esquema(con: sqlite3.Connection) -> None:
    cols = {r[1] for r in con.execute("PRAGMA table_info(clicks)")}
    for c, tipo in _COLS_CLICKS.items():
        if c not in cols:
            con.execute(f"ALTER TABLE clicks ADD COLUMN {c} {tipo}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_clicks_ts ON clicks(ts)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS visitas (
            id         INTEGER PRIMARY KEY,
            ts         TEXT NOT NULL,
            path       TEXT,
            origen     TEXT,
            referer    TEXT,
            sesion     TEXT,
            nueva      INTEGER DEFAULT 0,   -- 1 = primera página de la sesión
            ip         TEXT,
            user_agent TEXT,
            admin      INTEGER DEFAULT 0
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_visitas_ts ON visitas(ts)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS ips_test (
            ip     TEXT PRIMARY KEY,
            desde  TEXT NOT NULL,
            hasta  TEXT NOT NULL,
            nota   TEXT DEFAULT ''
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS conversiones (
            red            TEXT NOT NULL,
            id             TEXT NOT NULL,
            anunciante_id  TEXT,
            tienda         TEXT,
            fecha          TEXT,
            fecha_clic     TEXT,
            importe        REAL,
            comision       REAL,
            estado         TEXT,
            clickref       TEXT,
            clickref2      TEXT,
            clickref3      TEXT,
            url_origen     TEXT,
            dispositivo    TEXT,
            cupon          TEXT,
            actualizado_en TEXT,
            PRIMARY KEY (red, id)
        )
    """)
    # La IP de casa con la que se hizo la compra de prueba del iPhone (23-nov-2026)
    con.execute(
        "INSERT OR IGNORE INTO ips_test (ip, desde, hasta, nota) VALUES (?, ?, ?, ?)",
        ("188.86.254.214", "2026-04-01T00:00:00+00:00", datetime.now(timezone.utc).isoformat(),
         "IP de casa (compra de prueba del iPhone, 23-nov-2026)"),
    )


# ── Registro ─────────────────────────────────────────────────────────────────

_LIMPIO = {
    "canal": (re.compile(r"[^a-z0-9:_-]+"), 30),
    "lugar": (re.compile(r"[^A-Za-z0-9:._-]+"), 60),
    "origen": (re.compile(r"[^a-z0-9._-]+"), 40),
    "sesion": (re.compile(r"[^a-z0-9]+"), 24),
    "ref": (re.compile(r"[^A-Za-z0-9:._/-]+"), 80),
}


def limpio(campo: str, valor) -> str:
    patron, n = _LIMPIO[campo]
    return patron.sub("", str(valor or "").strip().lower() if campo != "lugar" and campo != "ref"
                      else str(valor or "").strip())[:n]


def ip_de(request) -> str:
    ip = request.headers.get("X-Forwarded-For", "")
    ip = ip.split(",")[0].strip() if ip else (request.client.host if request.client else "")
    return ip[:64]


def marcar_ip_test(con: sqlite3.Connection, ip: str, nota: str = "panel de admin") -> None:
    """Cada vez que se abre el panel, su IP pasa a ser 'nuestra' (hasta = ahora)."""
    if not ip:
        return
    ahora = datetime.now(timezone.utc).isoformat()
    con.execute(
        "INSERT INTO ips_test (ip, desde, hasta, nota) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ip) DO UPDATE SET hasta = excluded.hasta",
        (ip, ahora, ahora, nota),
    )


def registrar_click(con: sqlite3.Connection, request, *, deal_id: str, canal: str, tipo: str,
                    tienda: str = "", lugar: str = "", origen: str = "", sesion: str = "",
                    ref: str = "", etiqueta: str = "", admin: bool = False) -> None:
    con.execute(
        "INSERT INTO clicks (deal_id, canal, ip, ts, user_agent, tipo, tienda, lugar, origen, "
        "sesion, ref, etiqueta, admin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (deal_id, limpio("canal", canal) or "web", ip_de(request),
         datetime.now(timezone.utc).isoformat(),
         (request.headers.get("User-Agent") or "")[:300], tipo, (tienda or "")[:60],
         limpio("lugar", lugar), limpio("origen", origen), limpio("sesion", sesion),
         limpio("ref", ref), (etiqueta or "")[:80], 1 if admin else 0),
    )


def registrar_visita(con: sqlite3.Connection, request, datos: dict, admin: bool = False) -> None:
    path = str(datos.get("p") or "/")[:120]
    path = re.sub(r"[^A-Za-z0-9/._~%-]", "", path) or "/"
    referer = re.sub(r"[^a-z0-9.-]", "", str(datos.get("r") or "").lower())[:60]
    con.execute(
        "INSERT INTO visitas (ts, path, origen, referer, sesion, nueva, ip, user_agent, admin) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), path, limpio("origen", datos.get("o")) or "directo",
         referer, limpio("sesion", datos.get("s")), 1 if datos.get("n") else 0, ip_de(request),
         (request.headers.get("User-Agent") or "")[:300], 1 if admin else 0),
    )


# ── Persona, bot o prueba ────────────────────────────────────────────────────

_RAFAGA_DIA = 40      # >40 clics a tiendas desde una IP en un día: no es una persona


def _parse_ts(s: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class Clasificador:
    def __init__(self, con: sqlite3.Connection):
        self.test: dict[str, tuple] = {}
        for ip, desde, hasta, nota in con.execute("SELECT ip, desde, hasta, nota FROM ips_test"):
            d, h = _parse_ts(desde), _parse_ts(hasta)
            if d and h:
                self.test[ip] = (d - timedelta(days=1), h + timedelta(days=7), nota or "")
        self.rafagas: set = set()

    def __call__(self, ip: str, ua, ts: datetime | None, admin) -> tuple[str, str]:
        if admin:
            return "test", "sesión de admin abierta"
        t = self.test.get(ip or "")
        if t and ts and t[0] <= ts <= t[1]:
            return "test", f"IP nuestra: {t[2]}"
        m = motivo_bot(ip, ua)
        if m:
            return "bot", m
        if ua is not None and not str(ua).strip():
            return "bot", "sin user-agent"
        if ts and (ip, ts.date()) in self.rafagas:
            return "bot", f"más de {_RAFAGA_DIA} clics en un día desde la misma IP"
        return "humano", ""


# ── Dispositivo, navegador y origen ──────────────────────────────────────────

def dispositivo(ua) -> str:
    u = (ua or "").lower()
    if not u:
        return "desconocido"
    if "ipad" in u or "tablet" in u:
        return "tablet"
    if "mobi" in u or "iphone" in u or "android" in u:
        return "móvil"
    return "ordenador"


def navegador(ua) -> str:
    u = (ua or "").lower()
    if not u:
        return "desconocido"
    for frag, nombre in (("barcelona", "App de Threads"), ("instagram", "App de Instagram"),
                         ("fban", "App de Facebook"), ("fbav", "App de Facebook"),
                         ("telegram", "App de Telegram"), ("tiktok", "App de TikTok"),
                         ("bytedance", "App de TikTok"), ("gsa/", "App de Google"),
                         ("edg/", "Edge"), ("samsungbrowser", "Samsung Internet"),
                         ("opr/", "Opera"), ("firefox", "Firefox"), ("fxios", "Firefox"),
                         ("crios", "Chrome"), ("chrome", "Chrome"), ("safari", "Safari")):
        if frag in u:
            return nombre
    return "otro"


def tipo_de(deal_id: str, tipo) -> str:
    """Las filas de antes del 7-dic-2026 no tienen `tipo`: se deduce del id."""
    if tipo:
        return tipo
    d = deal_id or ""
    if d.startswith("bio:"):
        return "bio"
    if d.startswith("hist:"):
        return "historia"
    return "oferta"


_TIPOS_TIENDA = ("oferta", "cupon", "precio")      # clics que pueden acabar en venta

# La misma tienda se llama distinto según de dónde venga el dato: "Carrefour" en las
# ofertas, "Carrefour Supermercado Online" en los cupones y en AWIN, "Foot Locker ES"
# en la API de ventas… Para el panel, un solo nombre.
_NOMBRES = {"ElCorteIngles": "El Corte Inglés", "PCbox": "PCBox", "BAUHAUS": "Bauhaus",
            "BRICO DEPÔT": "Brico Depot", "adidas": "Adidas", "Paco Perfumerias": "Paco Perfumerías"}
_mapa_awin: dict | None = None


def tienda_canon(nombre) -> str:
    global _mapa_awin
    n = str(nombre or "").strip()
    if _mapa_awin is None:
        try:
            from scrapers.awin_feed import _MERCHANT_MAP
            _mapa_awin = dict(_MERCHANT_MAP)
        except Exception:
            _mapa_awin = {}
    n = _mapa_awin.get(n, n)
    n = re.sub(r"[\s_-]+(ES|Global)$", "", n)
    n = _mapa_awin.get(n, n)
    return _NOMBRES.get(n, n)


# ── Ventas de AWIN ───────────────────────────────────────────────────────────

_AWIN_API = "https://api.awin.com"
_awin_nombres: dict = {"ts": 0.0, "map": {}}


def _awin_programas(token: str, pid: str, sesion) -> dict:
    if time.time() - _awin_nombres["ts"] < 86400 and _awin_nombres["map"]:
        return _awin_nombres["map"]
    try:
        r = sesion.get(f"{_AWIN_API}/publishers/{pid}/programmes", params={"relationship": "joined"},
                       headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code == 200:
            _awin_nombres["map"] = {str(p.get("id")): p.get("name") or "" for p in r.json()}
            _awin_nombres["ts"] = time.time()
    except Exception as e:
        print(f"⚠️  AWIN programas: {e}")
    return _awin_nombres["map"]


def importar_awin(db_path: str) -> int:
    """Trae las ventas de los últimos 90 días (en tramos de 30: la API no deja más) y
    actualiza su estado: una venta 'pending' pasa a 'approved' o 'declined' semanas
    después."""
    token = os.getenv("AWIN_API_TOKEN", "")
    pid = os.getenv("AWIN_PUBLISHER_ID", "2935183")
    if not token:
        return 0
    import requests
    s = requests.Session()
    nombres = _awin_programas(token, pid, s)
    ahora = datetime.now(TZ).replace(microsecond=0, tzinfo=None)
    filas = []
    for k in range(3):
        fin = ahora - timedelta(days=30 * k)
        ini = fin - timedelta(days=30)
        try:
            r = s.get(f"{_AWIN_API}/publishers/{pid}/transactions/",
                      params={"startDate": ini.isoformat(), "endDate": fin.isoformat(),
                              "timezone": "Europe/Madrid", "dateType": "transaction"},
                      headers={"Authorization": f"Bearer {token}"}, timeout=40)
            if r.status_code != 200:
                print(f"⚠️  AWIN ventas HTTP {r.status_code}: {r.text[:160]}")
                continue
            filas += r.json() or []
        except Exception as e:
            print(f"⚠️  AWIN ventas: {e}")
        time.sleep(1)
    if not filas:
        return 0
    act = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(db_path) as con:
        asegurar_esquema(con)
        for t in filas:
            cr = t.get("clickRefs") or {}
            aid = str(t.get("advertiserId") or "")
            con.execute(
                "INSERT INTO conversiones (red, id, anunciante_id, tienda, fecha, fecha_clic, importe, comision, "
                "estado, clickref, clickref2, clickref3, url_origen, dispositivo, cupon, actualizado_en) "
                "VALUES ('awin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(red, id) DO UPDATE SET importe=excluded.importe, comision=excluded.comision, "
                "estado=excluded.estado, tienda=excluded.tienda, actualizado_en=excluded.actualizado_en",
                (str(t.get("id")), aid, nombres.get(aid) or t.get("advertiserName") or f"AWIN {aid}",
                 t.get("transactionDate"), t.get("clickDate"),
                 float((t.get("saleAmount") or {}).get("amount") or 0),
                 float((t.get("commissionAmount") or {}).get("amount") or 0),
                 t.get("commissionStatus") or "", cr.get("clickRef") or "", cr.get("clickRef2") or "",
                 cr.get("clickRef3") or "", t.get("publisherUrl") or "", t.get("clickDevice") or "",
                 t.get("voucherCode") or "", act),
            )
        con.commit()
    return len(filas)


# ── Resumen para el panel ────────────────────────────────────────────────────

_ORIGENES_BIO = "bio"


def _madrid(ts: datetime) -> datetime:
    return ts.astimezone(TZ)


def _top(counter: collections.Counter, n: int = 15) -> list:
    return [[k, v] for k, v in counter.most_common(n)]


def _pagina(path: str) -> str:
    p = (path or "/").split("?")[0]
    if p.startswith("/precio/"):
        return "/precio/…" if len(p) > 8 else "/precio"
    return p if len(p) < 70 else p[:70]


def _lugar_conversion(c: dict) -> str:
    """De dónde salió la venta: la etiqueta del clic (clickref2 = lugar) o, en las
    ventas de antes de las etiquetas, la página desde la que se pinchó."""
    if c.get("clickref2"):
        return c["clickref2"] if c.get("clickref") in ("", "web", None) else f"{c['clickref']} · {c['clickref2']}"
    if c.get("clickref"):
        return c["clickref"]
    u = urlparse(c.get("url_origen") or "")
    if u.netloc:
        path = u.path or "/"
        return ("Portada" if path == "/" else f"Página {path}") + " (sin etiqueta)"
    return "sin datos"


def resumen(con: sqlite3.Connection, dias: int = 30) -> dict:
    dias = max(1, min(int(dias or 30), 365))
    hasta = datetime.now(timezone.utc)
    desde = hasta - timedelta(days=dias)
    desde_iso = desde.isoformat()
    clasif = Clasificador(con)
    con.row_factory = sqlite3.Row

    clicks = con.execute(
        "SELECT c.id, c.deal_id, c.canal, c.ip, c.ts, c.user_agent, c.tipo, c.tienda, c.lugar, c.origen, "
        "c.sesion, c.ref, c.admin, d.titulo AS titulo, d.tienda AS d_tienda "
        "FROM clicks c LEFT JOIN deals_publicados d ON d.deal_id = c.deal_id WHERE c.ts >= ?",
        (desde_iso,),
    ).fetchall()

    # Ráfagas: misma IP, mismo día, demasiados clics a tiendas
    por_ip_dia = collections.Counter()
    filas = []
    for r in clicks:
        ts = _parse_ts(r["ts"])
        tipo = tipo_de(r["deal_id"], r["tipo"])
        filas.append((r, ts, tipo))
        if ts and tipo in _TIPOS_TIENDA:
            por_ip_dia[(r["ip"], ts.date())] += 1
    clasif.rafagas = {k for k, v in por_ip_dia.items() if v > _RAFAGA_DIA}

    tot = collections.Counter()
    serie = collections.defaultdict(collections.Counter)
    por_tipo, por_canal, por_lugar, por_tienda = (collections.Counter() for _ in range(4))
    por_origen_c, dispos, navs, bots_m, test_m = (collections.Counter() for _ in range(5))
    top_ofertas, top_cupones, top_precio, bio, externos = (collections.Counter() for _ in range(5))
    horas = [[0] * 24 for _ in range(7)]
    personas_click: set = set()
    sesiones_click: set = set()
    titulos = {}

    for r, ts, tipo in filas:
        clase, motivo = clasif(r["ip"], r["user_agent"], ts, r["admin"])
        dia = _madrid(ts).date().isoformat() if ts else "?"
        if tipo == "historia":
            continue                                   # eventos de lectura, no clics
        if tipo == "bio":
            if clase == "humano":
                bio[(r["deal_id"] or "")[4:]] += 1
                serie[dia]["entradas_bio"] += 1
            continue
        tot[clase] += 1
        serie[dia][clase] += 1
        if clase == "bot":
            bots_m[motivo] += 1
            continue
        if clase == "test":
            test_m[motivo] += 1
            continue
        # ── Solo personas a partir de aquí ──
        tienda = tienda_canon(r["tienda"] or r["d_tienda"] or "")
        por_tipo[tipo] += 1
        por_canal[r["canal"] or "?"] += 1
        por_lugar[r["lugar"] or f"({r['canal'] or '?'}, sin dato de lugar)"] += 1
        if tipo in _TIPOS_TIENDA:
            por_tienda[tienda or "?"] += 1
        por_origen_c[r["origen"] or "sin dato"] += 1
        dispos[dispositivo(r["user_agent"])] += 1
        navs[navegador(r["user_agent"])] += 1
        personas_click.add((r["ip"], (r["user_agent"] or "")[:80]))
        if r["sesion"]:
            sesiones_click.add(r["sesion"])
        if ts:
            m = _madrid(ts)
            horas[m.weekday()][m.hour] += 1
        if tipo == "oferta":
            top_ofertas[r["deal_id"]] += 1
            titulos[r["deal_id"]] = ((r["titulo"] or r["deal_id"])[:70], tienda)
        elif tipo == "cupon":
            top_cupones[(tienda, r["ref"] or "")] += 1
        elif tipo == "precio":
            top_precio[(r["ref"] or "", tienda)] += 1
        elif tipo == "externo":
            externos[r["ref"] or tienda or "?"] += 1

    # ── Visitas ──
    vis = con.execute(
        "SELECT ts, path, origen, sesion, nueva, ip, user_agent, admin FROM visitas WHERE ts >= ?",
        (desde_iso,),
    ).fetchall()
    vtot = collections.Counter()
    paginas, entradas, origen_v = (collections.Counter() for _ in range(3))
    sesiones_v: set = set()
    personas_v: set = set()
    vdispos = collections.Counter()
    for v in vis:
        ts = _parse_ts(v["ts"])
        clase, _ = clasif(v["ip"], v["user_agent"], ts, v["admin"])
        vtot[clase] += 1
        if clase != "humano":
            continue
        dia = _madrid(ts).date().isoformat() if ts else "?"
        serie[dia]["visitas"] += 1
        paginas[_pagina(v["path"])] += 1
        if v["sesion"]:
            if v["sesion"] not in sesiones_v:
                sesiones_v.add(v["sesion"])
                origen_v[v["origen"] or "directo"] += 1
                entradas[_pagina(v["path"])] += 1
                vdispos[dispositivo(v["user_agent"])] += 1
        personas_v.add((v["ip"], (v["user_agent"] or "")[:80]))

    # ── Ventas ──
    conv = [dict(x) for x in con.execute(
        "SELECT * FROM conversiones WHERE fecha >= ? ORDER BY fecha DESC",
        (_madrid(desde).replace(tzinfo=None).isoformat(),),
    ).fetchall()]
    ventas = {"n": 0, "importe": 0.0, "comision": 0.0, "por_estado": collections.Counter()}
    ventas_tienda = collections.defaultdict(lambda: [0, 0.0])
    ventas_lugar = collections.Counter()
    for c in conv:
        if c["estado"] == "declined":
            ventas["por_estado"]["rechazada"] += 1
            continue
        ventas["n"] += 1
        ventas["importe"] += c["importe"] or 0
        ventas["comision"] += c["comision"] or 0
        ventas["por_estado"]["aprobada" if c["estado"] == "approved" else "pendiente"] += 1
        vt = ventas_tienda[tienda_canon(c["tienda"]) or "?"]
        vt[0] += 1
        vt[1] += c["comision"] or 0
        ventas_lugar[_lugar_conversion(c)] += 1
        dia = (c["fecha"] or "")[:10]
        if dia:
            serie[dia]["ventas"] += 1

    # Tiendas: clics de personas + ventas (solo AWIN tiene ventas por API)
    tiendas = []
    nombres = set(por_tienda) | set(ventas_tienda)
    for t in nombres:
        n = por_tienda.get(t, 0)
        v, com = ventas_tienda.get(t, [0, 0.0])
        tiendas.append([t, n, v, round(com, 2)])
    tiendas.sort(key=lambda x: (-x[1], -x[2]))

    dias_lista = sorted(k for k in serie if k != "?")
    total_sesiones = len(sesiones_v)
    return {
        "desde": desde.isoformat(), "hasta": hasta.isoformat(), "dias": dias,
        "clics": {"humano": tot["humano"], "bot": tot["bot"], "test": tot["test"]},
        "clics_tienda": sum(por_tienda.values()),
        "personas_click": len(personas_click),
        "visitas": {"humano": vtot["humano"], "bot": vtot["bot"], "test": vtot["test"]},
        "sesiones": total_sesiones,
        "personas_visita": len(personas_v),
        "sesiones_con_clic": len(sesiones_click & sesiones_v),
        "visitas_desde": (con.execute("SELECT MIN(ts) FROM visitas").fetchone()[0] or ""),
        "ventas": {"n": ventas["n"], "importe": round(ventas["importe"], 2),
                   "comision": round(ventas["comision"], 2), "por_estado": dict(ventas["por_estado"])},
        "serie": [{"dia": d, **{k: serie[d].get(k, 0) for k in
                                ("humano", "bot", "test", "visitas", "ventas", "entradas_bio")}}
                  for d in dias_lista],
        "por_tipo": _top(por_tipo), "por_canal": _top(por_canal), "por_lugar": _top(por_lugar, 25),
        "por_origen_clics": _top(por_origen_c), "por_origen_visitas": _top(origen_v),
        "tiendas": tiendas[:30],
        "paginas": _top(paginas, 20), "entradas": _top(entradas, 15),
        "dispositivos": _top(dispos), "dispositivos_visita": _top(vdispos), "navegadores": _top(navs),
        "horas": horas,
        "top_ofertas": [[titulos.get(k, (k, ""))[0], titulos.get(k, (k, ""))[1], n]
                        for k, n in top_ofertas.most_common(15)],
        "top_cupones": [[t, ref, n] for (t, ref), n in top_cupones.most_common(10)],
        "top_precio": [[slug, t, n] for (slug, t), n in top_precio.most_common(10)],
        "externos": _top(externos, 10),
        "bio": _top(bio, 15),
        "bots_motivo": _top(bots_m, 12), "test_motivo": _top(test_m, 8),
        "ventas_lugar": _top(ventas_lugar),
        "conversiones": [{"fecha": c["fecha"], "fecha_clic": c["fecha_clic"], "tienda": tienda_canon(c["tienda"]),
                          "importe": c["importe"], "comision": c["comision"], "estado": c["estado"],
                          "lugar": _lugar_conversion(c), "dispositivo": c["dispositivo"], "red": c["red"]}
                         for c in conv[:50]],
        "ips_test": [[ip, t[2]] for ip, t in clasif.test.items()],
        "redes_sin_ventas": [
            "Tradedoubler (MediaMarkt, Desigual, Esdemarca…): hace falta una clave de informes del panel de TD",
            "Amazon: no tiene API de ganancias; con un tag por canal se ve en su propio panel",
        ],
    }
