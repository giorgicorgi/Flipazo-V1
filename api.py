"""
api.py — Servidor FastAPI para flipazo.es

Endpoints públicos:
  GET  /api/deals               → lista de deals (JSON)
  GET  /api/deals/count         → total de deals
  GET  /api/price-history/{id}  → historial de precios
  POST /api/deals/{id}/vote     → votar un deal
  GET  /r/{deal_id}             → redirect afiliado con tracking
  GET  /health

Endpoints admin (requieren JWT con role=admin en Authorization header):
  POST   /admin/login              → autenticar admin, recibe JWT
  GET    /admin/deals              → deals con métricas (clicks + votos)
  DELETE /admin/deals/bulk         → eliminar varios deals (body: {deal_ids:[...]})
  DELETE /admin/deals/{deal_id}    → eliminar deal
  GET    /admin/stats              → estadísticas generales

Auth OAuth (usuarios):
  GET  /auth/google                → redirige a Google OAuth
  GET  /auth/google/callback       → callback de Google, devuelve JWT de usuario
  GET  /auth/apple                 → redirige a Apple OAuth
  POST /auth/apple/callback        → callback Apple (form_post), devuelve JWT
  GET  /auth/me                    → perfil del usuario autenticado

Arranque:
  venv/bin/uvicorn api:app --host 0.0.0.0 --port 8080
"""

import base64
import hashlib
import hmac as _hmac
import json
import os
import re as _re
import secrets
import smtplib
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import requests as _http
from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

# La regla de 'precio habitual' vive en el pipeline: el panel la importa en vez
# de reimplementarla, para que admin y producción no puedan divergir.
from scrapers.price_drop import referencia_de_serie
from analytics.bots import es_bot as _es_bot
from analytics import metricas as _met
from affiliate.link_builder import etiquetar as _etiquetar
from pydantic import BaseModel

load_dotenv()

DB_PATH = "flipazo_deals.db"

# ── Admin & JWT ────────────────────────────────────────────────────────────────
ADMIN_USERNAME  = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD  = os.getenv("ADMIN_PASSWORD", "")   # contraseña en .env (no en git)
JWT_SECRET      = os.getenv("JWT_SECRET", secrets.token_hex(32))
JWT_ADMIN_HOURS = 12    # horas de validez del token admin
JWT_USER_HOURS  = 720   # 30 días para tokens de usuario

# ── Cookie settings ────────────────────────────────────────────────────────────
_COOKIE_SECURE = os.getenv("ENV", "production") != "development"
_COOKIE_DOMAIN = ".flipazo.es" if _COOKIE_SECURE else None

# ── Google OAuth ───────────────────────────────────────────────────────────────
GOOGLE_CLIENT_ID     = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI  = os.getenv(
    "GOOGLE_REDIRECT_URI", "https://api.flipazo.es/auth/google/callback"
)

# ── Apple OAuth ────────────────────────────────────────────────────────────────
APPLE_CLIENT_ID    = os.getenv("APPLE_CLIENT_ID", "")   # Service ID de Apple
APPLE_REDIRECT_URI = os.getenv(
    "APPLE_REDIRECT_URI", "https://api.flipazo.es/auth/apple/callback"
)

# ── Threads OAuth (setup one-time) ─────────────────────────────────────────────
THREADS_APP_ID     = os.getenv("THREADS_APP_ID",     "1472052057551805")
THREADS_APP_SECRET = os.getenv("THREADS_APP_SECRET", "")
THREADS_REDIRECT   = "https://api.flipazo.es/auth/threads/callback"
THREADS_TOKEN       = os.getenv("THREADS_TOKEN", "")
THREADS_USER_ID_ENV = os.getenv("THREADS_USER_ID", "")

# ── Frontend (para redirects post-OAuth) ───────────────────────────────────────
FRONTEND_CUENTA = os.getenv("FRONTEND_CUENTA", "https://flipazo.es/cuenta")
API_URL         = os.getenv("API_URL",          "https://api.flipazo.es")

# ── Email (Gmail SMTP para verificación de cuentas) ────────────────────────────
EMAIL_ADDRESS      = os.getenv("EMAIL_ADDRESS",      "")
EMAIL_APP_PASSWORD = os.getenv("EMAIL_APP_PASSWORD", "")
# Proveedor SMTP. Por defecto Gmail en 587 (el 465 lo bloquea Hetzner). Con un
# proveedor de boletines basta cambiar el .env: Brevo → smtp-relay.brevo.com:587
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")

# ── WhatsApp Cloud API ─────────────────────────────────────────────────────────
WA_PHONE_NUMBER_ID  = os.getenv("WA_PHONE_NUMBER_ID", "")
WA_TOKEN            = os.getenv("WA_TOKEN", "")
WA_VERIFY_TOKEN     = os.getenv("WA_VERIFY_TOKEN", "flipazo_wa_verify")  # token de verificación webhook

# ── OAuth state store en memoria (anti-CSRF) ───────────────────────────────────
_oauth_states: dict[str, float] = {}

# ── Rate-limit para flags de expiración (IP:deal_id → expiry timestamp) ────────
_flag_rate_limit: dict[str, float] = {}
_FLAG_COOLDOWN = 3600  # 1 h por IP por deal — evita multivoto del mismo usuario
# Protocolo de revisión: cuántos flags independientes hacen falta para expirar
# un deal que NO se pudo verificar automáticamente (resultado None).
# Verificación positiva (resultado True) expira con 1 solo flag; este umbral
# solo aplica al caso "no verificable" para evitar falsos expirados.
_FLAG_CONSENSUS_MIN = 3

# ── Verificación automática de precio a 3/7 días ───────────────────────────────
_VERIFIER_INTERVAL_S = 3 * 3600   # cada cuánto despierta el loop de verificación
# Recién publicadas: el 1-dic-2026 MediaMarkt acabó su Black Friday a las 09:00 y
# seguimos publicando precios de su feed de las 05:42 hasta la noche; 216 ofertas
# vivas estaban más caras y el verificador no las miraba hasta el día 3. Ahora las
# de las últimas 72 h se revisan en cada pasada (3 h) con un precio que se pueda leer.
_VERIFIER_RECIENTES_H = 72
_VERIFIER_RECIENTES_MAX = 800
_VERIFIER_FIRST_DELAY_S = 90      # espera antes de la 1ª pasada (no competir con el arranque)
_VERIFIER_SUBIDA_TOL = 1.02       # subida > 2% sobre el 1er descuento → expirado
_VERIFIER_BAJADA_TOL = 0.98       # bajada > 2% (y ≥1€) → "¡Aún más rebajado!"
_VERIFIER_MAX_POR_PASADA = 200    # límite de deals por pasada (no saturar)
# Revisión recurrente: pasado el día 7 nadie volvía a mirar el precio y quedaban
# ofertas de junio vivas con precios que ya no existían (Wiz Light Bar anunciada a
# 23,90 € con 89,99 € reales el 29-nov). Cada oferta viva se revisa cada 7 días.
_VERIFIER_REC_DIAS = 7
_VERIFIER_REC_POR_PASADA = 500    # 4 pasadas/día → ~2.000/día, el catálogo vivo en ≤7 días


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="Flipazo API", version="2.0.0")

# Compresión: /api/deals?limit=500 pesaba 541 KB en crudo (JSON muy repetitivo,
# comprime ~5:1). Con un filtro puesto la web pide el catálogo entero por páginas.
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://flipazo.es",
        "https://www.flipazo.es",
        "http://localhost",
        "http://127.0.0.1",
    ],
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    allow_headers=["Content-Type", "Authorization"],
    allow_credentials=True,
)


# ── DB helper ──────────────────────────────────────────────────────────────────

def _get_db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


# ── JWT helpers ────────────────────────────────────────────────────────────────

def _jwt_create(payload: dict, expire_hours: int) -> str:
    """Genera un JWT HS256 firmado con JWT_SECRET."""
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b'=')
    body = {**payload, "exp": int(time.time()) + expire_hours * 3600, "iat": int(time.time())}
    body_enc = base64.urlsafe_b64encode(
        json.dumps(body, separators=(',', ':')).encode()
    ).rstrip(b'=')
    msg = header + b'.' + body_enc
    sig = _hmac.new(JWT_SECRET.encode(), msg, hashlib.sha256).digest()
    return (msg + b'.' + base64.urlsafe_b64encode(sig).rstrip(b'=')).decode()


def _jwt_decode(token: str) -> dict | None:
    """Verifica y decodifica un JWT. Devuelve None si inválido o expirado."""
    try:
        h, p, s = token.split('.')
        expected = _hmac.new(JWT_SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        actual   = base64.urlsafe_b64decode(s + '==')
        if not _hmac.compare_digest(expected, actual):
            return None
        payload = json.loads(base64.urlsafe_b64decode(p + '=='))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _set_user_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        "flipazo_user_jwt", token,
        httponly=True, secure=_COOKIE_SECURE, samesite="lax",
        max_age=JWT_USER_HOURS * 3600, path="/", domain=_COOKIE_DOMAIN,
    )

def _set_admin_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        "flipazo_admin_jwt", token,
        httponly=True, secure=_COOKIE_SECURE, samesite="strict",
        max_age=JWT_ADMIN_HOURS * 3600, path="/", domain=_COOKIE_DOMAIN,
    )

def _clear_user_cookie(response: Response) -> None:
    response.delete_cookie("flipazo_user_jwt", path="/", domain=_COOKIE_DOMAIN)

def _clear_admin_cookie(response: Response) -> None:
    response.delete_cookie("flipazo_admin_jwt", path="/", domain=_COOKIE_DOMAIN)


def _require_admin(request: Request) -> dict | None:
    """Valida JWT admin desde cookie httpOnly (fallback: Authorization header)."""
    token = request.cookies.get("flipazo_admin_jwt", "")
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        return None
    payload = _jwt_decode(token)
    return payload if payload and payload.get("role") == "admin" else None


def _require_user(request: Request) -> dict | None:
    """Valida JWT de usuario desde cookie httpOnly (fallback: Authorization header)."""
    token = request.cookies.get("flipazo_user_jwt", "")
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        return None
    payload = _jwt_decode(token)
    return payload if payload and payload.get("role") == "user" else None


# ── Password helpers ───────────────────────────────────────────────────────────

def _hash_password(password: str) -> str:
    salt = os.urandom(16)
    key  = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
    return salt.hex() + ":" + key.hex()

def _verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, key_hex = stored.split(":")
        salt = bytes.fromhex(salt_hex)
        key  = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
        return _hmac.compare_digest(key.hex(), key_hex)
    except Exception:
        return False

def _send_email(to: str, subject: str, html: str) -> bool:
    """Envía por SMTP. Host, puerto y credenciales salen del .env para poder
    cambiar de proveedor sin tocar código.

    ⚠️ Puerto 587 con STARTTLS, no 465: Hetzner tiene bloqueada la salida por
    465, así que la versión anterior (SMTP_SSL a smtp.gmail.com:465) se quedaba
    esperando hasta el timeout y NINGÚN correo de verificación llegaba nunca.
    El fallo era mudo porque el except solo imprimía en el log del servicio."""
    host = SMTP_HOST or "smtp.gmail.com"
    port = SMTP_PORT or 587
    user = SMTP_USER or EMAIL_ADDRESS
    pwd  = SMTP_PASS or EMAIL_APP_PASSWORD
    if not user or not pwd:
        print("⚠️  Email no configurado — verificación omitida")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = MAIL_FROM or f"Flipazo <{user}>"
        msg["To"]      = to
        msg.attach(MIMEText(html, "html", "utf-8"))
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30) as srv:
                srv.login(user, pwd)
                srv.sendmail(user, to, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=30) as srv:
                srv.starttls()
                srv.login(user, pwd)
                srv.sendmail(user, to, msg.as_string())
        return True
    except Exception as e:
        print(f"❌ Email error ({host}:{port}): {e}")
        return False

# ── OAuth state helpers ────────────────────────────────────────────────────────

def _gen_state() -> str:
    state = secrets.token_urlsafe(16)
    _oauth_states[state] = time.time() + 600  # válido 10 min
    expired = [k for k, v in _oauth_states.items() if v < time.time()]
    for k in expired:
        _oauth_states.pop(k, None)
    return state


def _verify_state(state: str) -> bool:
    exp = _oauth_states.pop(state, None)
    return bool(exp and exp > time.time())


# ── Users helper ───────────────────────────────────────────────────────────────

def _upsert_user(user_id: str, email: str, name: str, avatar_url: str, provider: str):
    """Crea o actualiza un usuario en la BD (upsert)."""
    now = datetime.now(timezone.utc).isoformat()
    with _get_db() as con:
        con.execute("""
            INSERT INTO users (id, email, name, avatar_url, provider, premium, created_at, last_login)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                email      = excluded.email,
                name       = COALESCE(NULLIF(excluded.name,       ''), users.name),
                avatar_url = COALESCE(NULLIF(excluded.avatar_url, ''), users.avatar_url),
                last_login = excluded.last_login
        """, (user_id, email, name, avatar_url, provider, now, now))
        con.commit()


# ── Cache de precios del feed Tradedoubler (para chequeo de subida de precio) ───

_td_price_cache: dict[str, float] = {}   # url_key → precio_actual
_td_price_cache_ts: dict[str, float] = {} # fid → timestamp de última descarga
_TD_PRICE_CACHE_TTL = 6 * 3600           # 6 horas
# Feeds que el pipeline baja una vez al día (todos menos MediaMarkt y Desigual): su
# copia en disco vale hasta 24 h; el feed de Tradedoubler tampoco cambia más a menudo
_TD_COPIA_DIARIA_S = 24 * 3600


def _td_ttl(fid: str) -> int:
    return _TD_PRICE_CACHE_TTL if fid in ("24915", "256429") else _TD_COPIA_DIARIA_S
_td_feed_cargado: dict[str, bool] = {}   # fid → la última descarga fue buena


# Id de producto en un enlace TD: product(<fid>-<id>). El id NO siempre es numérico:
# Desigual (25WAKA132000U), The Beauty Corner, Eureka, Braun, Tiendanimal y Suunto lo
# tienen alfanumérico, y hasta el 3-dic-2026 el patrón exigía dígitos → ninguna de sus
# ofertas se verificaba contra el feed. El verificador abría el enlace, Desigual servía
# su home con un 200 para los productos retirados y la oferta seguía viva meses.
_TD_PID_RE = _re.compile(r'product\((\d+)-([^)]+)\)')
_TD_AGOTADO = ("out of stock", "outofstock", "sold out", "unavailable", "not available",
               "no disponible", "sin stock", "agotado")


def _td_campo(fields, nombre: str) -> str:
    n = nombre.lower()
    if isinstance(fields, dict):
        return str(next((v for k, v in fields.items() if str(k).lower() == n), "") or "")
    if isinstance(fields, list):
        for f in fields:
            if isinstance(f, dict) and str(f.get("name") or "").lower() == n:
                return str(f.get("value") or "")
    return ""


# Feeds con estructura INVERTIDA (formato Google Shopping): priceHistory es el precio
# REGULAR y el rebajado va en un campo (Desigual "Sale price", Tiendanimal "sale_price").
# Mismo criterio que el pipeline que los publica (tradedoubler_feed._filtrar_desigual /
# _filtrar_sale_price); en el resto manda priceHistory, como en _observacion_historial.
_TD_FEEDS_INVERTIDOS = {"256429": "sale price", "50625": "sale_price"}
# Feeds con un producto por TALLA: la oferta sigue viva mientras quede alguna talla del
# mismo modelo+color (Desigual: los 12 primeros caracteres de la referencia; el enlace ya
# va a la ficha del modelo+color, ver affiliate/link_builder.desigual_sin_talla)
_TD_FAMILIA = {"256429": 12}


def _td_num(v) -> float | None:
    """Mismo criterio que tradedoubler_feed._parse_precio: Tiendanimal manda
    "19.99 EUR" y un float() a pelo lo daba por ilegible → se leía el precio regular y
    se expiraban ofertas buenas (3-dic-2026)."""
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    t = _re.sub(r"[^\d.,]", "", str(v or ""))
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        f = float(t)
        return f if f > 0 else None
    except ValueError:
        return None


def _td_precio_hoy(p: dict, fid: str) -> float | None:
    """Precio de hoy de un producto del feed TD, o None si está agotado o sin precio.
    En un feed invertido sin precio rebajado el producto ya no está en oferta: se
    devuelve el regular (más caro que lo publicado → la oferta expira)."""
    o = (p.get("offers") or [{}])[0]
    disp = (o.get("availability") or "").lower().replace("_", " ").strip()
    if disp and (disp in ("0", "false", "no") or any(x in disp for x in _TD_AGOTADO)):
        return None
    ph = o.get("priceHistory") or []
    regular = _td_num((ph[0].get("price") or {}).get("value")) if ph else None
    campos = p.get("fields", {})
    if fid in _TD_FEEDS_INVERTIDOS:
        rebajado = _td_num(_td_campo(campos, _TD_FEEDS_INVERTIDOS[fid]))
        return min(x for x in (regular, rebajado) if x) if (regular or rebajado) else None
    if regular:
        return regular
    for c in ("sale_price", "sale price", "discount_price", "price"):
        v = _td_num(_td_campo(campos, c))
        if v:
            return v
    return None


def _load_td_prices(fid: str) -> None:
    """Descarga el feed completo de un fid y rellena la caché de precios."""
    token = os.getenv("TRADEDOUBLER_TOKEN", "")
    if not token:
        return
    try:
        # Copia en disco del pipeline (scrapers/td_cache.py): si la bajó él hace menos de
        # lo que vale esta caché, no se pide otra vez a Tradedoubler.
        from scrapers import td_cache
        productos, edad_h = td_cache.leer(fid, _td_ttl(fid) / 3600)
        if not productos:
            url = f"https://api.tradedoubler.com/1.0/productsUnlimited.json;fid={fid}?token={token}"
            r = _http.get(url, timeout=60)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            productos = r.json().get("products", [])
            if not productos:
                raise RuntimeError("feed sin productos")
            td_cache.guardar(fid, productos)
            edad_h = 0.0
        nuevos: dict[str, float] = {}
        for p in productos:
            p_url = ((p.get("offers") or [{}])[0]).get("productUrl", "")
            m = _TD_PID_RE.search(p_url or "")
            price = _td_precio_hoy(p, fid) if m else None
            if m and price:
                nuevos[f"{m.group(1)}-{m.group(2)}"] = price
        if not nuevos:
            raise RuntimeError("feed sin precios legibles")
        if fid in _TD_FAMILIA:
            n = _TD_FAMILIA[fid]
            for k, v in list(nuevos.items()):
                fk = f"{fid}-~{k.split('-', 1)[1][:n]}"
                nuevos[fk] = min(v, nuevos.get(fk, v))
        # Primero se añade lo nuevo y DESPUÉS se quita lo que ya no está: así un hilo que
        # consulte a la vez nunca ve "fuera del feed" un producto que sigue en él.
        viejos = [k for k in _td_price_cache if k.startswith(f"{fid}-") and k not in nuevos]
        _td_price_cache.update(nuevos)
        for k in viejos:
            _td_price_cache.pop(k, None)
        # La caché caduca cuando la caduque la foto (si vino del disco, ya tenía edad)
        _td_price_cache_ts[fid] = time.time() - edad_h * 3600
        _td_feed_cargado[fid] = True
        print(f"📦 TD price cache fid={fid}: {len(nuevos)} precios"
              + (f" (copia del pipeline de hace {edad_h * 60:.0f} min)" if edad_h else " (descargado)"))
    except Exception as e:
        # 1-dic-2026: un 429 dejaba la caché vacía SIN marcar el intento, así que cada
        # oferta volvía a pedir el feed (cientos de peticiones seguidas → más 429) y
        # todas parecían "fuera del feed" → la revisión las expiraba como retiradas.
        # Ahora: se reintenta en 15 min y, mientras, el precio es "desconocido".
        _td_price_cache_ts[fid] = time.time() - _td_ttl(fid) + 900
        _td_feed_cargado[fid] = False
        print(f"⚠️ TD price cache fid={fid} error: {e} — reintento en 15 min")


def _td_current_price(click_url: str) -> float | None:
    """
    Devuelve el precio actual en el feed TD para una URL pdt.tradedoubler.com.
    Descarga el feed completo la primera vez (caché 6h).
    Retorna None si el producto no está en el feed (puede haber sido retirado).
    """
    m = _TD_PID_RE.search(click_url or "")
    if not m:
        return None
    fid, pid = m.group(1), m.group(2)
    # Refrescar caché si es necesaria
    ts = _td_price_cache_ts.get(fid, 0)
    if time.time() - ts > _td_ttl(fid):
        _load_td_prices(fid)
    precio = _td_price_cache.get(f"{fid}-{pid}")  # None si producto no en feed
    if precio is None and fid in _TD_FAMILIA:
        precio = _td_price_cache.get(f"{fid}-~{pid[:_TD_FAMILIA[fid]]}")   # otra talla
    return precio


# Desigual sin feed: su web sirve la HOME con un 200 para lo retirado, pero la
# `canonical` lo delata — ficha (/es_ES/25WWEWX3.html) o portada (/es_ES/). Llega en los
# primeros ~16 KB de la página (que pesa ~900 KB): se lee solo el principio. Respaldo
# para cuando Tradedoubler da 429 (3-dic-2026: 10 h seguidas sin poder bajar el feed).
_DESIGUAL_CANON_RE = _re.compile(rb'rel="canonical" href="([^"]*)"')


def _desigual_existe(url_afiliado: str) -> bool | None:
    m = _re.search(r'url\((.*)\)\s*$', url_afiliado or "")
    if not m:
        return None
    import urllib.parse as _up
    dest = _up.unquote(m.group(1))
    if "desigual.com" not in dest:
        return None
    try:
        r = _http.get(dest, stream=True, timeout=10, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "es-ES,es;q=0.9"})
        buf, canon = b"", None
        for trozo in r.iter_content(16384):
            buf += trozo
            mc = _DESIGUAL_CANON_RE.search(buf)
            if mc or len(buf) > 300_000:
                canon = mc.group(1).decode("utf-8", "ignore") if mc else None
                break
        r.close()
        if r.status_code != 200 or not canon:
            return None
        if _re.search(r"/es_ES/[A-Za-z0-9]{6,}\.html$", canon):
            return True
        if _re.search(r"desigual\.com/es_ES/?$", canon):
            return False
    except Exception:
        pass
    return None


def _td_retirado(url_afiliado: str) -> bool | None:
    """¿Producto TD retirado? True si no está en el feed (bien descargado) o, en Desigual
    sin feed, si su web ya no tiene la ficha. False si sigue. None si no se sabe."""
    m = _TD_PID_RE.search(url_afiliado or "") if "tradedoubler.com" in (url_afiliado or "") else None
    if not m:
        return None
    if _td_current_price(url_afiliado) is not None:
        return False
    if _td_feed_cargado.get(m.group(1)):
        return True
    if m.group(1) == "256429":
        existe = _desigual_existe(url_afiliado)
        if existe is False:
            # Desigual sirve la portada de forma puntual a una ficha que existe (1 de 58
            # en la limpieza del 3-dic): "retirada" solo con dos respuestas seguidas
            time.sleep(1.5)
            existe = _desigual_existe(url_afiliado)
        return None if existe is None else not existe
    return None


# ── Verificación ligera de precio expirado ─────────────────────────────────────

def _check_price_expired(url_afiliado: str, precio_stored: float = 0, timeout: int = 5) -> bool | None:
    """
    Comprueba si el producto ya no está disponible.
    Retorna True (expirado), False (activo), o None (no se pudo verificar → revisión manual).
    """
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "es-ES,es;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

        url = url_afiliado

        # Links Tradedoubler estándar (pdt.tradedoubler.com) — verificación doble:
        # 1) Precio actual via TD API (caché 6h): si subió >15% → expirado
        # 2) URL directa MediaMarkt para check de disponibilidad (404)
        if "tradedoubler.com" in url_afiliado and _TD_PID_RE.search(url_afiliado):
            td_current = _td_current_price(url_afiliado)
            if td_current is None:
                # Fuera del feed = retirado… SOLO si el feed se descargó bien. Si la
                # descarga falló (429), no sabemos nada: no se expira.
                return _td_retirado(url_afiliado)
            if precio_stored > 0 and td_current > precio_stored * 1.15:
                # Precio subió más del 15% respecto al precio del deal → expirado
                return True
            # En el feed y al precio → viva. Solo en MediaMarkt se mira además su web (el
            # feed puede ir por detrás del stock). Antes se construía la URL de MediaMarkt
            # con el id de CUALQUIER tienda TD (Quiksilver, Tefal, PCBox…).
            td_m = _TD_PID_RE.search(url_afiliado)
            if td_m.group(1) != "24915":
                return False
            url = f"https://www.mediamarkt.es/es/product/_{td_m.group(2)}.html"

        elif "clk.tradedoubler.com" in url_afiliado and "&url=" in url_afiliado:
            # Deep links propios (clk.tradedoubler.com/click?p=PID&a=AID&url=DEST_URL)
            # El &url= contiene la URL real del producto (Esdemarca, PCBox, etc.).
            # clk.tradedoubler.com hace redirect JS — requests no lo sigue.
            # Extraemos la URL destino y la verificamos directamente.
            import urllib.parse as _up
            qs = _up.parse_qs(_up.urlparse(url_afiliado).query)
            dest = _up.unquote(qs.get("url", [""])[0])
            if not dest:
                return None
            url = dest

        elif "tdvisit." in url_afiliado:
            # TD white-label (tdvisit.esdemarca.com, etc.) — JS redirect, no verificable via web
            return None

        elif "awin1.com" in url_afiliado or "awin.com/cread" in url_afiliado:
            # Enlaces AWIN (Padel Market): la disponibilidad real está en el feed AWIN
            # (campo in_stock), no en el HTML. La ficha tiene "agotado" en variantes de
            # talla / relacionados y falseaba la expiración de TODO el catálogo → None.
            # La frescura de Padel la da el pipeline (solo republica productos in_stock).
            return None

        resp = _http.get(url, headers=headers, timeout=timeout, allow_redirects=True)

        if resp.status_code in (404, 410):
            return True

        # Cloudflare, WAF o error de servidor — no sabemos el estado real
        if resp.status_code in (403, 503) or "challenge" in resp.url:
            return None

        content = resp.text.lower()

        # Amazon CAPTCHA (opfcaptcha.amazon.es) — el VPS Hetzner recibe esto sistemáticamente
        if "opfcaptcha" in content or "api-services-support@amazon.com" in content:
            return None

        # Cloudflare challenge HTML
        if 'id="challenge-form"' in content or "just a moment" in content:
            return None

        # TD white-label JS redirect (TradeDoublerGUID meta tag)
        if "tradedoublerguid" in content:
            return None

        # Esdemarca: stock 100% JS/AJAX — indetectable en HTML estático.
        # Si la URL de respuesta conserva el mismo ID de producto → activo.
        # Si redirigió a otro ID o a una página sin ID → producto retirado.
        if "esdemarca.com" in resp.url:
            req_id_m  = _re.search(r'-(\d{6,})\.html', url)
            resp_id_m = _re.search(r'-(\d{6,})\.html', resp.url)
            if req_id_m and resp_id_m and req_id_m.group(1) == resp_id_m.group(1):
                return False  # URL conserva el mismo producto → activo
            if req_id_m and resp_id_m and req_id_m.group(1) != resp_id_m.group(1):
                return True   # redirigido a otro producto/categoría
            if req_id_m and not resp_id_m:
                return True   # redirigido a página sin ID → retirado

        signals = [
            "actualmente no disponible", "currently unavailable",
            "no está disponible", "este artículo no está disponible",
            "temporalmente sin existencias", "out of stock",
            "producto no encontrado", "página no encontrada",
            "agotado",
        ]
        return any(s in content for s in signals)

    except Exception:
        return None  # Error de red → revisión manual


def _notify_admin_expiry(deal_id: str, titulo: str, resultado: bool | None) -> None:
    """Envía notificación Telegram al admin con el resultado de la verificación."""
    try:
        token    = os.getenv("TELEGRAM_BOT_TOKEN", "")
        admin_id = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "")
        if not token or not admin_id:
            return
        if resultado is True:
            estado = "❌ <b>EXPIRADO</b> — marcado automáticamente en web"
        elif resultado is False:
            estado = "✅ Precio verificado — sigue activo"
        else:
            estado = (
                "⚠️ <b>No verificable automáticamente</b> (Cloudflare/JS redirect)\n"
                "Por favor, revisa manualmente y marca desde el panel admin."
            )
        msg = (
            f"🚩 <b>Alerta de oferta expirada</b>\n\n"
            f"{estado}\n\n"
            f"<b>{titulo[:70]}</b>\n"
            f"🔗 <code>/api/deals/{deal_id}/flag-expired</code>"
        )
        _http.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": admin_id, "text": msg, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        print(f"❌ Notify admin error: {e}")


def _background_check_expiry(deal_id: str, url_afiliado: str, titulo: str, precio_stored: float = 0) -> None:
    """
    Hilo background: verifica si la oferta expiró, actualiza BD y notifica al admin.
    Usado cuando la verificación sincrónica no pudo confirmar el estado.
    """
    try:
        resultado = _check_price_expired(url_afiliado, precio_stored=precio_stored)

        with _get_db() as con:
            if resultado is True:
                con.execute(
                    "UPDATE deals_publicados SET expirado = 1 WHERE deal_id = ?",
                    (deal_id,),
                )
                con.commit()
                print(f"🔴 Deal marcado expirado (bg): {titulo[:50]}")

        _notify_admin_expiry(deal_id, titulo, resultado)
    except Exception as e:
        print(f"❌ Background expiry check error: {e}")


# ── Verificación automática de precio a 3/7 días ───────────────────────────────

def _precio_actual_amazon(url_afiliado: str, dias: int = 4) -> float | None:
    """Precio actual de un deal Amazon leído del propio historial (sin CAPTCHA).

    El pipeline registra precios Amazon en price_history continuamente; usamos la
    observación más reciente (últimos 4 días) del ASIN como precio actual.
    Devuelve None si no hay dato reciente.
    """
    m = _re.search(r'/dp/([A-Z0-9]{10})', url_afiliado or "")
    if not m:
        return None
    asin = m.group(1)
    desde = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%d")
    try:
        with _get_db() as con:
            row = con.execute(
                "SELECT precio FROM price_history "
                "WHERE asin = ? AND tienda = 'Amazon' AND fecha >= ? AND precio > 0 "
                "ORDER BY fecha DESC LIMIT 1",
                (asin, desde),
            ).fetchone()
        if row and row["precio"]:
            return float(row["precio"])
    except Exception:
        pass
    return None


def _precio_actual_deal(url_afiliado: str, tienda: str, dias: int = 4) -> float | None:
    """Devuelve el precio numérico actual de un deal según su tienda, o None si no se puede.

    - Tiendas TD (pdt.tradedoubler.com): precio del feed (caché 6h).
    - Amazon: última observación de price_history (sin CAPTCHA).
    - Resto: None (solo se podrá hacer check de disponibilidad).
    """
    url = url_afiliado or ""
    if "tradedoubler.com" in url and _TD_PID_RE.search(url):
        return _td_current_price(url)
    if tienda == "Amazon" or "amazon.es/dp/" in url or "/dp/" in url:
        return _precio_actual_amazon(url, dias)
    v = _precio_indice_vivas(url, dias)
    if v:                                  # 0 = agotada: eso lo dice _agotada_segun_feed
        return v
    if "decathlon" in url:
        return _precio_decathlon(url, dias)
    return None


def _precio_indice_vivas(url: str, dias: int) -> float | None:
    """Precio de hoy según el índice que deja el pipeline al leer el feed (scrapers/vivas.py):
    AWIN (Foot Locker, Padel Market, ECI…) y Esdemarca. 0 = el feed la da agotada."""
    from scrapers import vivas
    if "awin1.com" in url:
        idx, _ = vivas.leer("awin", dias * 24)
        return idx.get(vivas.clave_awin(url))
    if "esdemarca" in url and "tradedoubler.com" in url:
        idx, _ = vivas.leer("esdemarca", dias * 24)
        return idx.get(vivas.clave_esdemarca(url))
    return None


def _agotada_segun_feed(url: str, dias: int = 2) -> bool:
    return _precio_indice_vivas(url or "", dias) == 0


def _precio_decathlon(url: str, dias: int) -> float | None:
    """Decathlon: pca= del enlace = model_id de nuestro histórico diario del feed."""
    m = _re.search(r"pca=(\d+)", url or "")
    if not m:
        return None
    desde = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%d")
    try:
        with _get_db() as con:
            row = con.execute("SELECT precio FROM decathlon_precios WHERE model_id = ? AND fecha >= ? "
                              "AND precio > 0 ORDER BY fecha DESC LIMIT 1", (m.group(1), desde)).fetchone()
        return float(row[0]) if row else None
    except Exception:
        return None


def _verificar_un_deal(con, deal: dict, hito: str) -> None:
    """Verifica el precio de un deal y aplica el efecto (expirado / más rebajado).

    `hito` es 'verif_3d' o 'verif_7d' — el checkpoint que se marca como procesado.
    Reusa _precio_actual_deal (precio numérico) y _check_price_expired (disponibilidad).
    """
    deal_id      = deal["deal_id"]
    titulo       = deal["titulo"] or ""
    tienda       = deal["tienda"] or ""
    url_afiliado = deal["url_afiliado"] or ""
    # Base de comparación: precio del 1er descuento (inmutable). Fallback al precio actual.
    precio_base  = float(deal["precio_publicado"] or deal["precio"] or 0)

    ahora        = datetime.now(timezone.utc).isoformat()
    precio_act   = _precio_actual_deal(url_afiliado, tienda)

    expirado     = False
    mas_rebajado = False
    subio        = False
    nuevo_precio = None

    if precio_act is not None and precio_act > 0 and precio_base > 0:
        if precio_act > precio_base * _VERIFIER_SUBIDA_TOL:
            # Subió. Si aún es un −40% real contra el "antes", se corrige el precio; si no,
            # expirada. Hasta el 7-dic-2026 expiraba siempre: 12 de 49 ofertas de Amazon
            # caducadas en esa semana seguían siendo −40% o más (Nespresso −51%, Jabra −54%).
            if _sigue_chollo(precio_act, deal["precio_original"]):
                subio, nuevo_precio = True, precio_act
            else:
                expirado = True
        elif precio_act < precio_base * _VERIFIER_BAJADA_TOL and (precio_base - precio_act) >= 1.0:
            mas_rebajado = True        # bajó aún más
            nuevo_precio = precio_act
    else:
        # Sin precio numérico → check de disponibilidad/subida por URL (bool/None).
        # Solo expira con confirmación positiva; None (no verificable) no toca el deal.
        if _check_price_expired(url_afiliado, precio_stored=precio_base, timeout=5) is True:
            expirado = True

    # ── Aplicar resultado ──────────────────────────────────────────────────────
    if expirado:
        con.execute(
            f"UPDATE deals_publicados SET expirado = 1, precio_verificado = ?, "
            f"precio_verificado_en = ?, {hito} = 1 WHERE deal_id = ?",
            (precio_act if precio_act is not None else None, ahora, deal_id),
        )
        print(f"🔴 [verif {hito}] expirado (subió/retirado): {titulo[:50]}")
        threading.Thread(
            target=_notify_admin_expiry, args=(deal_id, titulo, True), daemon=True
        ).start()
    elif mas_rebajado:
        precio_original = float(deal["precio_original"] or 0)
        descuento = (round((1 - nuevo_precio / precio_original) * 100)
                     if precio_original > 0 else deal["descuento_pct"])
        con.execute(
            f"UPDATE deals_publicados SET mas_rebajado = 1, precio = ?, descuento_pct = ?, "
            f"precio_verificado = ?, precio_verificado_en = ?, precio_actualizado_en = ?, "
            f"{hito} = 1 WHERE deal_id = ?",
            (nuevo_precio, descuento, nuevo_precio, ahora, ahora, deal_id),
        )
        print(f"📉 [verif {hito}] más rebajado {precio_base:.2f}→{nuevo_precio:.2f}€: {titulo[:50]}")
    elif subio:
        precio_original = float(deal["precio_original"] or 0)
        descuento = round((1 - nuevo_precio / precio_original) * 100)
        con.execute(
            f"UPDATE deals_publicados SET mas_rebajado = 0, precio = ?, descuento_pct = ?, "
            f"precio_verificado = ?, precio_verificado_en = ?, precio_actualizado_en = ?, "
            f"vivo_confirmado_en = ?, {hito} = 1 WHERE deal_id = ?",
            (nuevo_precio, descuento, nuevo_precio, ahora, ahora, ahora, deal_id),
        )
        print(f"📈 [verif {hito}] subió {precio_base:.2f}→{nuevo_precio:.2f}€ pero sigue −{descuento}%: {titulo[:50]}")
    else:
        # Sin cambio relevante (o no verificable): solo registrar la verificación y el hito.
        con.execute(
            f"UPDATE deals_publicados SET precio_verificado = ?, precio_verificado_en = ?, "
            f"{hito} = 1 WHERE deal_id = ?",
            (precio_act if precio_act is not None else None, ahora, deal_id),
        )


def _verificar_precios_pendientes() -> int:
    """Una pasada: verifica deals que cruzaron el hito de 3d o 7d sin procesar.

    Devuelve el número de deals verificados. Cada deal va en su propio try/except
    para que un fallo puntual no detenga la pasada.
    """
    cols = ("deal_id, titulo, tienda, url_afiliado, precio, precio_publicado, "
            "precio_original, descuento_pct")
    procesados = 0
    with _get_db() as con:
        # Hito de 3 días (no procesado y con ≥3 días de antigüedad).
        deals_3d = con.execute(
            f"SELECT {cols} FROM deals_publicados "
            "WHERE COALESCE(expirado,0)=0 AND COALESCE(verif_3d,0)=0 "
            "AND publicado_en <= datetime('now','-3 days') "
            "AND publicado_en > datetime('now','-7 days') "
            "ORDER BY publicado_en ASC LIMIT ?",
            (_VERIFIER_MAX_POR_PASADA,),
        ).fetchall()
        # Hito de 7 días (no procesado y con ≥7 días de antigüedad).
        deals_7d = con.execute(
            f"SELECT {cols} FROM deals_publicados "
            "WHERE COALESCE(expirado,0)=0 AND COALESCE(verif_7d,0)=0 "
            "AND publicado_en <= datetime('now','-7 days') "
            "ORDER BY publicado_en ASC LIMIT ?",
            (_VERIFIER_MAX_POR_PASADA,),
        ).fetchall()

        for hito, deals in (("verif_3d", deals_3d), ("verif_7d", deals_7d)):
            for r in deals:
                try:
                    _verificar_un_deal(con, dict(r), hito)
                    con.commit()
                    procesados += 1
                except Exception as e:
                    print(f"⚠️ verificador deal {r['deal_id'][:8]} error: {e}")
    if procesados:
        print(f"✅ Verificador de precios: {procesados} deals procesados")
    return procesados


def _precio_en_historial(url_afiliado: str, tienda: str, dias: int = 3, pid: str = "") -> float | None:
    """Último precio del producto en price_history (últimos 3 días), por su enlace.

    Los feeds (AWIN, TD, Barrabes, Mammoth…) guardan el precio diario con el propio
    enlace del producto como clave: es la forma barata de saber el precio de hoy
    sin abrir la web de la tienda."""
    if not url_afiliado:
        return None
    desde = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%d")
    try:
        with _get_db() as con:
            # Por el enlace, y si no, por la clave de producto del histórico (hist_pid:
            # las ofertas por bajada propia de ECI/Adidas/Deporte Outlet se guardan así)
            for clave in [c for c in (url_afiliado, pid) if c]:
                row = con.execute(
                    "SELECT precio FROM price_history WHERE asin = ? AND tienda = ? "
                    "AND fecha >= ? AND precio > 0 ORDER BY fecha DESC LIMIT 1",
                    (clave, tienda, desde),
                ).fetchone()
                if row and row["precio"]:
                    return float(row["precio"])
        return None
    except Exception:
        return None


def _sigue_chollo(precio: float, precio_original) -> bool:
    """¿Sigue siendo un −40% real contra el precio de referencia? Si un chollo sube de
    51,24 a 53,95 € y el "antes" es 90 €, sigue siendo un −40%: se corrige el precio en
    vez de expirarlo (Columbia Peakfreak, 3-dic-2026)."""
    try:
        po = float(precio_original or 0)
        return po > 0 and (1 - float(precio) / po) * 100 >= 40
    except (TypeError, ValueError, ZeroDivisionError):
        return False


def _clave_producto(url: str) -> str | None:
    """Mismo producto, aunque se publicara con otro enlace: product(fid-id) de TD, número
    de producto en la URL (Esdemarca…), p= de AWIN, ASIN, pca= de Decathlon."""
    from scrapers import vivas
    url = url or ""
    m = _TD_PID_RE.search(url)
    if m:
        return f"td:{m.group(1)}-{m.group(2)}"
    if "tradedoubler.com" in url:
        k = vivas.clave_esdemarca(url)
        return f"url:{k}" if k else None
    if "awin1.com" in url:
        k = vivas.clave_awin(url)
        return f"awin:{k}" if k else None
    m = _re.search(r"/dp/([A-Z0-9]{10})", url) or _re.search(r"pca=(\d+)", url)
    return f"id:{m.group(1)}" if m else None


def _dedup_vivas() -> int:
    """Un producto, una oferta viva: si está publicado varias veces (Esdemarca republicaba
    cada día el mismo), se queda la copia más reciente y las demás se expiran."""
    with _get_db() as con:
        filas = con.execute("SELECT deal_id, tienda, url_afiliado FROM deals_publicados "
                            "WHERE COALESCE(expirado,0) = 0 ORDER BY publicado_en DESC").fetchall()
        vistos, repes = set(), []
        for did, tienda, url in filas:
            k = _clave_producto(url)
            if not k:
                continue
            if (tienda, k) in vistos:
                repes.append(did)
            else:
                vistos.add((tienda, k))
        if repes:
            ahora = datetime.now(timezone.utc).isoformat()
            con.executemany("UPDATE deals_publicados SET expirado = 1, precio_verificado_en = ? WHERE deal_id = ?",
                            [(ahora, d) for d in repes])
            con.commit()
            print(f"🧹 Duplicados: {len(repes)} copias del mismo producto expiradas (queda la más reciente)")
    return len(repes)


def _revisar_vigente(con, deal: dict, web: bool = True, dias: int | None = None) -> str:
    """Revisión recurrente de una oferta viva. Devuelve 'expirado', 'subio', 'bajo' o 'igual'.

    - Por encima del precio del 1er descuento (+2%) → expirada: el chollo ya no existe.
    - Subió respecto a lo que enseñamos pero sigue en el 1er descuento o por debajo
      (p. ej. tras un "¡Aún más rebajado!" que ya pasó) → se corrige el precio y se
      quita la etiqueta.
    - Bajó más → precio nuevo y "¡Aún más rebajado!", comprobado hoy.
    - Sin precio numérico → comprobación de disponibilidad; solo expira con un sí claro.
      Con web=False (banner de Navidad) no se abre la web: devuelve 'sin_dato'.
    Un precio leído (feed o histórico reciente) que no la expira deja `vivo_confirmado_en`:
    es la prueba de vida que exige el banner de Navidad.
    """
    deal_id  = deal["deal_id"]
    tienda   = deal["tienda"] or ""
    url      = deal["url_afiliado"] or ""
    mostrado = float(deal["precio"] or 0)
    primero  = float(deal["precio_publicado"] or 0) or mostrado
    ahora    = datetime.now(timezone.utc).isoformat()

    if _agotada_segun_feed(url, dias or 2):
        con.execute("UPDATE deals_publicados SET expirado = 1, precio_verificado_en = ? WHERE deal_id = ?",
                    (ahora, deal_id))
        return "expirado"            # el feed de la tienda la da agotada
    precio_act = (_precio_actual_deal(url, tienda, dias or 4)
                  or _precio_en_historial(url, tienda, dias or 3, deal.get("hist_pid") or ""))

    if precio_act and precio_act > 0 and mostrado > 0:
        if precio_act > primero * _VERIFIER_SUBIDA_TOL and not _sigue_chollo(precio_act, deal.get("precio_original")):
            con.execute(
                "UPDATE deals_publicados SET expirado = 1, precio_verificado = ?, "
                "precio_verificado_en = ? WHERE deal_id = ?", (precio_act, ahora, deal_id))
            return "expirado"
        cambio = None
        if precio_act > mostrado * _VERIFIER_SUBIDA_TOL:
            cambio, rebajado = "subio", 0
        elif precio_act < mostrado * _VERIFIER_BAJADA_TOL and (mostrado - precio_act) >= 1.0:
            cambio, rebajado = "bajo", 1
        if cambio:
            p_orig = float(deal["precio_original"] or 0)
            desc = round((1 - precio_act / p_orig) * 100) if p_orig > 0 else deal["descuento_pct"]
            con.execute(
                "UPDATE deals_publicados SET precio = ?, descuento_pct = ?, mas_rebajado = ?, "
                "precio_verificado = ?, precio_verificado_en = ?, precio_actualizado_en = ?, "
                "vivo_confirmado_en = ? WHERE deal_id = ?",
                (precio_act, desc, rebajado, precio_act, ahora, ahora, ahora, deal_id))
            return cambio
        con.execute(
            "UPDATE deals_publicados SET precio_verificado = ?, precio_verificado_en = ?, "
            "vivo_confirmado_en = ? WHERE deal_id = ?", (precio_act, ahora, ahora, deal_id))
        return "igual"

    if not web:
        # TD fuera del feed bien descargado (o Desigual sin ficha en su web) = retirado
        if _td_retirado(url) is True:
            con.execute("UPDATE deals_publicados SET expirado = 1, precio_verificado_en = ? "
                        "WHERE deal_id = ?", (ahora, deal_id))
            return "expirado"
        return "sin_dato"

    if _check_price_expired(url, precio_stored=mostrado, timeout=5) is True:
        con.execute(
            "UPDATE deals_publicados SET expirado = 1, precio_verificado_en = ? WHERE deal_id = ?",
            (ahora, deal_id))
        return "expirado"
    # Sin veredicto: se sella la fecha igualmente para que la cola avance.
    con.execute("UPDATE deals_publicados SET precio_verificado_en = ? WHERE deal_id = ?",
                (ahora, deal_id))
    return "igual"


def _precio_historial_tras(url_afiliado: str, tienda: str, desde_fecha: str) -> float | None:
    """Último precio en price_history observado DESPUÉS del día `desde_fecha`.
    price_history guarda la PRIMERA observación de cada día (INSERT OR IGNORE): la del
    mismo día de la publicación puede ser de antes de la bajada y parecer "más cara"."""
    claves = [url_afiliado]
    m = _re.search(r'/dp/([A-Z0-9]{10})', url_afiliado or "")
    if m:
        claves.append(m.group(1))
    try:
        with _get_db() as con:
            row = con.execute(
                f"SELECT precio FROM price_history WHERE asin IN ({','.join('?' * len(claves))}) "
                "AND tienda = ? AND fecha > ? AND precio > 0 ORDER BY fecha DESC LIMIT 1",
                (*claves, tienda, desde_fecha)).fetchone()
        return float(row["precio"]) if row else None
    except Exception:
        return None


def _verificar_recientes() -> dict:
    """Ofertas vivas de las últimas 72 h: si su precio de hoy (feed TD en vivo, o una
    observación del histórico posterior al día de publicación) supera el publicado,
    se expiran; si cambió sin pasarse, se corrige. Sin precio fiable no se toca nada:
    aquí no se hacen comprobaciones por web (eso ya lo hace la revisión semanal)."""
    cuenta = {"expirado": 0, "subio": 0, "bajo": 0, "igual": 0, "sin_precio": 0}
    ahora = datetime.now(timezone.utc)
    with _get_db() as con:
        deals = con.execute(
            "SELECT deal_id, titulo, tienda, url_afiliado, precio, precio_publicado, precio_original, "
            "descuento_pct, publicado_en FROM deals_publicados "
            "WHERE COALESCE(expirado,0)=0 AND publicado_en >= ? "
            "AND (precio_verificado_en IS NULL OR precio_verificado_en < ?) "
            "ORDER BY publicado_en DESC LIMIT ?",
            ((ahora - timedelta(hours=_VERIFIER_RECIENTES_H)).isoformat(),
             (ahora - timedelta(hours=2)).isoformat(), _VERIFIER_RECIENTES_MAX)).fetchall()
        for r in deals:
            d = dict(r)
            url, tienda = d["url_afiliado"] or "", d["tienda"] or ""
            try:
                m_td = _TD_PID_RE.search(url) if "tradedoubler.com" in url else None
                if m_td:
                    act = _td_current_price(url)
                    if act is None and _td_retirado(url) is True:
                        # Fuera del feed (o agotado) con el feed bien descargado: retirada
                        con.execute("UPDATE deals_publicados SET expirado = 1, precio_verificado_en = ? "
                                    "WHERE deal_id = ?", (ahora.isoformat(), d["deal_id"]))
                        con.commit()
                        cuenta["expirado"] += 1
                        continue
                else:
                    act = _precio_historial_tras(url, tienda, (d["publicado_en"] or "")[:10])
                if not act:
                    cuenta["sin_precio"] += 1
                    continue
                mostrado = float(d["precio"] or 0)
                primero = float(d["precio_publicado"] or 0) or mostrado
                ts = ahora.isoformat()
                if act > primero * _VERIFIER_SUBIDA_TOL and not _sigue_chollo(act, d.get("precio_original")):
                    con.execute("UPDATE deals_publicados SET expirado = 1, precio_verificado = ?, "
                                "precio_verificado_en = ? WHERE deal_id = ?", (act, ts, d["deal_id"]))
                    cuenta["expirado"] += 1
                elif act > mostrado * _VERIFIER_SUBIDA_TOL or (
                        act < mostrado * _VERIFIER_BAJADA_TOL and (mostrado - act) >= 1.0):
                    p_orig = float(d["precio_original"] or 0)
                    desc = round((1 - act / p_orig) * 100) if p_orig > 0 else d["descuento_pct"]
                    bajo = act < mostrado
                    con.execute("UPDATE deals_publicados SET precio = ?, descuento_pct = ?, mas_rebajado = ?, "
                                "precio_verificado = ?, precio_verificado_en = ?, precio_actualizado_en = ?, "
                                "vivo_confirmado_en = ? WHERE deal_id = ?",
                                (act, desc, 1 if bajo else 0, act, ts, ts, ts, d["deal_id"]))
                    cuenta["bajo" if bajo else "subio"] += 1
                else:
                    con.execute("UPDATE deals_publicados SET precio_verificado = ?, precio_verificado_en = ?, "
                                "vivo_confirmado_en = ? WHERE deal_id = ?", (act, ts, ts, d["deal_id"]))
                    cuenta["igual"] += 1
                con.commit()
            except Exception as e:
                print(f"⚠️ revisión reciente {d['deal_id'][:8]}: {e}")
    if deals:
        print(f"⏱️ Revisión de recientes (≤{_VERIFIER_RECIENTES_H} h): {len(deals)} — {cuenta}")
    return cuenta


def _verificar_vigentes() -> dict:
    """Una pasada de la revisión recurrente: ofertas vivas ya pasadas por el hito de 7 días
    cuya última comprobación tiene ≥_VERIFIER_REC_DIAS días. Las más olvidadas primero.
    Sin aviso al admin por cada una (serían cientos): solo el resumen en el log."""
    cols = ("deal_id, titulo, tienda, url_afiliado, precio, precio_publicado, "
            "precio_original, descuento_pct, hist_pid")
    cuenta = {"expirado": 0, "subio": 0, "bajo": 0, "igual": 0}
    with _get_db() as con:
        deals = con.execute(
            f"SELECT {cols} FROM deals_publicados "
            "WHERE COALESCE(expirado,0)=0 AND COALESCE(verif_7d,0)=1 "
            "AND (precio_verificado_en IS NULL OR precio_verificado_en < ?) "
            "ORDER BY COALESCE(precio_verificado_en, '') ASC, publicado_en ASC LIMIT ?",
            ((datetime.now(timezone.utc) - timedelta(days=_VERIFIER_REC_DIAS)).isoformat(),
             _VERIFIER_REC_POR_PASADA),
        ).fetchall()
        for r in deals:
            try:
                cuenta[_revisar_vigente(con, dict(r))] += 1
                con.commit()
            except Exception as e:
                print(f"⚠️ revisión 7d deal {r['deal_id'][:8]} error: {e}")
    if deals:
        print(f"🔁 Revisión semanal: {len(deals)} ofertas — {cuenta['expirado']} expiradas, "
              f"{cuenta['subio']} subieron (precio corregido), {cuenta['bajo']} bajaron, "
              f"{cuenta['igual']} sin cambio")
    return cuenta


def _price_verifier_loop() -> None:
    """Loop daemon: ejecuta una pasada de verificación cada _VERIFIER_INTERVAL_S."""
    time.sleep(_VERIFIER_FIRST_DELAY_S)
    while True:
        try:
            _dedup_vivas()
        except Exception as e:
            print(f"❌ Duplicados error: {e}")
        try:
            _verificar_navidad()
        except Exception as e:
            print(f"❌ Prueba de vida banner Navidad error: {e}")
        try:
            _verificar_recientes()
        except Exception as e:
            print(f"❌ Revisión de recientes error: {e}")
        try:
            _verificar_precios_pendientes()
        except Exception as e:
            print(f"❌ Price verifier loop error: {e}")
        try:
            _verificar_vigentes()
        except Exception as e:
            print(f"❌ Revisión semanal error: {e}")
        try:
            _revision_precio_de_siempre()
        except Exception as e:
            print(f"❌ Revisión de los 30 días error: {e}")
        try:
            _indexnow_precios()
        except Exception as e:
            print(f"❌ IndexNow precios error: {e}")
        try:
            _anonimizar_registros()
        except Exception as e:
            print(f"❌ Anonimizar registros error: {e}")
        time.sleep(_VERIFIER_INTERVAL_S)


_ultima_revision_30d = 0.0
_ultima_anonimizacion = 0.0


def _anonimizar_registros() -> None:
    """Una vez al día: lo que diga /privacidad sobre el plazo de los datos técnicos
    (IP, navegador) de visitas y clics se cumple aquí. Ver analytics/metricas.py."""
    global _ultima_anonimizacion
    if time.time() - _ultima_anonimizacion < 20 * 3600:
        return
    _ultima_anonimizacion = time.time()
    with _get_db() as con:
        n = _met.anonimizar_antiguos(con)
    if any(n.values()):
        print(f"🧹 Datos técnicos de más de {_met.MESES_DATOS_TECNICOS} meses anonimizados: {n}")
_ultimo_indexnow_precios = 0.0
_INDEXNOW_KEY = "b18d9ae0f353b8f3b3b91546ee319570"


def _indexnow_precios() -> None:
    """Una vez al día, avisa a IndexNow (Bing, Yandex…) de que las páginas de precio
    han cambiado: el precio de hoy es nuevo cada día. La búsqueda de ChatGPT tira del
    índice de Bing, y de ahí llegó la venta del iPhone del 9-dic-2026."""
    global _ultimo_indexnow_precios
    if time.time() - _ultimo_indexnow_precios < 20 * 3600:
        return
    _ultimo_indexnow_precios = time.time()
    datos = _vig_datos()
    urls = [_VIG_BASE] + [f"{_VIG_BASE}/{s}" for s, d in datos.items() if d.get("mejor")]
    r = _http.post("https://api.indexnow.org/indexnow", timeout=20, json={
        "host": "www.flipazo.es", "key": _INDEXNOW_KEY,
        "keyLocation": f"https://www.flipazo.es/{_INDEXNOW_KEY}.txt", "urlList": urls})
    print(f"📣 IndexNow: {len(urls)} páginas de precio → HTTP {r.status_code}")


def _revision_precio_de_siempre() -> None:
    """Una vez al día, ¿sigue siendo rebaja? Cada oferta tiene un solo juez (scrapers/veredicto.py):
      · «antes» que anuncia la TIENDA (Padel Market, Foot Locker, MediaMarkt, Desigual,
        Esdemarca…) → la tienda: si su feed de hoy ya no la rebaja ≥40 %, expira.
      · «antes» calculado por NOSOTROS (Decathlon, ToysRus, modo histórico) → la regla de
        los 30 días con nuestro historial.
    Si la tienda dice que es oferta, es oferta, diga lo que diga nuestro historial (9-dic-2026)."""
    global _ultima_revision_30d
    if time.time() - _ultima_revision_30d < 20 * 3600:
        return
    _ultima_revision_30d = time.time()
    from scrapers.veredicto import revisar_precio_de_siempre, revisar_rebaja_de_tienda
    with _get_db() as con:
        r = revisar_rebaja_de_tienda(con)
        print(f"🏷️  Revisión de la tienda: {r['revisadas']} vivas con «antes» de la tienda, {r['encontradas']} en su feed "
              f"de hoy, {r['expiradas']} que la tienda ya no rebaja {r['por_tienda'] or ''}, "
              f"«antes» actualizado en {r['antes_corregido']}")
        r = revisar_precio_de_siempre(con)
    print(f"🗓️  Revisión de los 30 días («antes» nuestro): {r['revisadas']} vivas, {r['expiradas']} ya no eran rebaja "
          f"{r['por_tienda'] or ''}")


_verifier_started = False

def _start_price_verifier() -> None:
    """Arranca el thread del verificador una sola vez."""
    global _verifier_started
    if _verifier_started:
        return
    _verifier_started = True
    threading.Thread(target=_price_verifier_loop, daemon=True).start()
    print("🕒 Verificador de precios 3/7d arrancado (cada 6h)")


# ── Ventas de AWIN (analytics/metricas.py) ───────────────────────────────────
_conversiones_started = False


def _conversiones_loop() -> None:
    time.sleep(60)
    while True:
        try:
            n = _met.importar_awin(DB_PATH)
            if n:
                print(f"💶 Ventas AWIN: {n} transacciones de los últimos 90 días al día")
        except Exception as e:
            print(f"⚠️  Ventas AWIN: {e}")
        time.sleep(3 * 3600)


def _start_conversiones() -> None:
    global _conversiones_started
    if _conversiones_started:
        return
    _conversiones_started = True
    threading.Thread(target=_conversiones_loop, daemon=True).start()


# ── Startup: migraciones en caliente ─────────────────────────────────────────

@app.on_event("startup")
def _ensure_schema():
    """Migraciones suaves al arrancar: añade columnas y tablas si no existen."""
    with _get_db() as con:
        # Columnas nuevas en deals_publicados
        for col_def in [
            "votes_up        INTEGER DEFAULT 0",
            "votes_down      INTEGER DEFAULT 0",
            "categoria       TEXT    DEFAULT ''",
            "pros            TEXT    DEFAULT '[]'",
            "contras         TEXT    DEFAULT '[]'",
            "flags_expirado  INTEGER DEFAULT 0",
            "expirado        INTEGER DEFAULT 0",
            # Discovery layer
            "deal_score      INTEGER DEFAULT 0",
            "hook            TEXT    DEFAULT ''",
            "social_context  TEXT    DEFAULT ''",
            "emotional_tags  TEXT    DEFAULT '[]'",
            "stock_qty       INTEGER DEFAULT 0",
            "precio_actualizado_en TEXT DEFAULT NULL",
            # Verificación automática de precio a 3/7 días
            "precio_publicado     REAL",
            "precio_verificado    REAL",
            "precio_verificado_en TEXT DEFAULT NULL",
            # Última vez que un precio real (feed o histórico reciente) confirmó que la
            # oferta sigue: el banner de Navidad solo enseña ofertas con prueba de vida
            "vivo_confirmado_en   TEXT DEFAULT NULL",
            "mas_rebajado         INTEGER DEFAULT 0",
            "verif_3d             INTEGER DEFAULT 0",
            "verif_7d             INTEGER DEFAULT 0",
            "pocas_unidades  TEXT DEFAULT ''",
            "tallas          TEXT DEFAULT ''",
            # Ficha de producto generada bajo demanda (Haiku) al abrir el detalle
            "ficha_ia          TEXT DEFAULT ''",
            "ficha_generada_en TEXT DEFAULT NULL",
        ]:
            try:
                con.execute(f"ALTER TABLE deals_publicados ADD COLUMN {col_def}")
            except Exception:
                pass  # columna ya existe

        # Historial de precios
        con.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                asin            TEXT NOT NULL,
                tienda          TEXT NOT NULL DEFAULT 'Amazon',
                precio          REAL NOT NULL,
                precio_original REAL,
                fecha           TEXT NOT NULL,
                PRIMARY KEY (asin, tienda, fecha)
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_ph_asin ON price_history(asin, tienda)")

        # Clicks
        con.execute("""
            CREATE TABLE IF NOT EXISTS clicks (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                deal_id TEXT NOT NULL,
                canal   TEXT NOT NULL DEFAULT 'desconocido',
                ip      TEXT,
                ts      TEXT NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_clicks_deal ON clicks(deal_id)")
        # El User-Agent es lo único que distingue de verdad a un bot de una
        # persona: sin él, el contador de /mis-links contaba como visitantes los
        # 207 rangos del crawler de Meta. Los clics anteriores a hoy lo tienen
        # vacío y se siguen filtrando por rango de IP (ver analytics/bots.py).
        try:
            con.execute("ALTER TABLE clicks ADD COLUMN user_agent TEXT DEFAULT ''")
        except Exception:
            pass  # columna ya existe
        con.execute("CREATE INDEX IF NOT EXISTS idx_clicks_ip_ts ON clicks(ip, ts)")

        # Usuarios (OAuth + email)
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id                 TEXT PRIMARY KEY,
                email              TEXT,
                name               TEXT,
                avatar_url         TEXT DEFAULT '',
                provider           TEXT DEFAULT 'google',
                premium            INTEGER DEFAULT 0,
                stripe_customer_id TEXT DEFAULT '',
                created_at         TEXT NOT NULL,
                last_login         TEXT NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")

        # Columnas nuevas en users (email auth + newsletter)
        for col_def in [
            "password_hash       TEXT    DEFAULT ''",
            "email_verified      INTEGER DEFAULT 0",
            "verification_token  TEXT    DEFAULT ''",
            "newsletter          INTEGER DEFAULT 0",
        ]:
            try:
                con.execute(f"ALTER TABLE users ADD COLUMN {col_def}")
            except Exception:
                pass

        # Favoritos
        con.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                user_id    TEXT NOT NULL,
                deal_id    TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, deal_id)
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_fav_user ON favorites(user_id)")

        # Preferencias "Para ti" + vinculación con el bot de Telegram.
        # cats/subcats/stores van como JSON: la forma la define el frontend
        # (mismas categorías y subcategorías que los filtros de la web).
        con.execute("""
            CREATE TABLE IF NOT EXISTS user_prefs (
                user_id      TEXT PRIMARY KEY,
                cats         TEXT    DEFAULT '[]',
                subcats      TEXT    DEFAULT '{}',
                stores       TEXT    DEFAULT '[]',
                precio_min   REAL    DEFAULT 0,
                precio_max   REAL,
                tg_chat_id   TEXT    DEFAULT '',
                tg_code      TEXT    DEFAULT '',
                tg_enabled   INTEGER DEFAULT 1,
                tg_last_sent TEXT    DEFAULT '',
                updated_at   TEXT    NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_prefs_tg   ON user_prefs(tg_chat_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_prefs_code ON user_prefs(tg_code)")

        # Boletín "Para ti" por correo. La frecuencia la elige el usuario:
        #   diario | semanal | alternos | dias   (dias → email_dias, 0=lunes … 6=domingo)
        # 'semanal' usa el primer día de email_dias como día de envío.
        for col_def in [
            "email_enabled   INTEGER DEFAULT 0",
            "email_freq      TEXT    DEFAULT 'semanal'",
            "email_dias      TEXT    DEFAULT '[0]'",
            "email_last_sent TEXT    DEFAULT ''",
        ]:
            try:
                con.execute(f"ALTER TABLE user_prefs ADD COLUMN {col_def}")
            except Exception:
                pass

        # Blog posts
        con.execute("""
            CREATE TABLE IF NOT EXISTS blog_posts (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                slug             TEXT    UNIQUE NOT NULL,
                titulo           TEXT    NOT NULL,
                resumen          TEXT    DEFAULT '',
                contenido        TEXT    DEFAULT '',
                imagen_url       TEXT    DEFAULT '',
                publicado        INTEGER DEFAULT 0,
                created_at       TEXT    NOT NULL,
                updated_at       TEXT    NOT NULL,
                meta_description TEXT    DEFAULT '',
                tags             TEXT    DEFAULT '',
                og_title         TEXT    DEFAULT '',
                schema_type      TEXT    DEFAULT 'Article'
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_blog_slug ON blog_posts(slug)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_blog_pub  ON blog_posts(publicado, created_at)")

        # Columnas SEO/AEO en blog_posts (migracion suave)
        for col_def in [
            "meta_description TEXT DEFAULT ''",
            "tags             TEXT DEFAULT ''",
            "og_title         TEXT DEFAULT ''",
            "schema_type      TEXT DEFAULT 'Article'",
        ]:
            try:
                con.execute(f"ALTER TABLE blog_posts ADD COLUMN {col_def}")
            except Exception:
                pass

        # Páginas estáticas editables
        con.execute("""
            CREATE TABLE IF NOT EXISTS paginas (
                slug       TEXT PRIMARY KEY,
                content    TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT ''
            )
        """)

        # Comentarios de deals
        con.execute("""
            CREATE TABLE IF NOT EXISTS deal_comments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                deal_id     TEXT    NOT NULL,
                user_id     TEXT    NOT NULL,
                user_name   TEXT    NOT NULL DEFAULT '',
                user_avatar TEXT    NOT NULL DEFAULT '',
                content     TEXT    NOT NULL,
                created_at  TEXT    NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_dc_deal ON deal_comments(deal_id, created_at)")

        # Deals borrados manualmente — nunca se vuelven a publicar
        con.execute("""
            CREATE TABLE IF NOT EXISTS deals_borrados (
                deal_id    TEXT PRIMARY KEY,
                titulo     TEXT,
                tienda     TEXT,
                precio     REAL,
                borrado_en TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS wa_suscriptores (
                telefono   TEXT PRIMARY KEY,
                nombre     TEXT DEFAULT '',
                activo     INTEGER DEFAULT 1,
                alta_en    TEXT NOT NULL,
                baja_en    TEXT
            )
        """)
        # Promociones/cupones AWIN (las escribe el pipeline; la API solo las lee)
        con.execute("""
            CREATE TABLE IF NOT EXISTS promociones (
                promo_id     TEXT PRIMARY KEY,
                tienda       TEXT,
                titulo       TEXT,
                descripcion  TEXT DEFAULT '',
                codigo       TEXT DEFAULT '',
                url          TEXT,
                start_date   TEXT DEFAULT '',
                end_date     TEXT DEFAULT '',
                estado       TEXT DEFAULT 'active',
                capturada_en TEXT,
                publicada_tg INTEGER DEFAULT 0
            )
        """)

        # Cupones retirados: se marcan, no se borran (los escribe el pipeline)
        try:
            if "retirada_en" not in {r[1] for r in con.execute("PRAGMA table_info(promociones)")}:
                con.execute("ALTER TABLE promociones ADD COLUMN retirada_en TEXT")
        except Exception as e:
            print(f"⚠️  promociones.retirada_en: {e}")
        # Registro de cada publicación, cambio de precio y caducidad (scrapers/archivo.py)
        try:
            from scrapers.archivo import asegurar_registro_publicaciones
            asegurar_registro_publicaciones(con)
        except Exception as e:
            print(f"⚠️  registro de publicaciones: {e}")
        # Métricas: columnas de clics, visitas, IPs nuestras y ventas (analytics/metricas.py)
        try:
            _met.asegurar_esquema(con)
        except Exception as e:
            print(f"⚠️  esquema de métricas: {e}")

        # Backfill precio_publicado (migración única): deals históricos toman su precio
        # actual como "primer descuento" base para la verificación a 3/7 días.
        try:
            con.execute(
                "UPDATE deals_publicados SET precio_publicado = precio "
                "WHERE precio_publicado IS NULL AND precio IS NOT NULL"
            )
        except Exception:
            pass

        con.commit()

    # Arrancar el verificador automático de precios (3/7 días) en background.
    _start_price_verifier()
    _start_conversiones()


# ── Modelos ────────────────────────────────────────────────────────────────────

class VoteBody(BaseModel):
    direction: str  # "up" | "down"


class AdminLoginBody(BaseModel):
    username: str
    password: str


class PatchDealBody(BaseModel):
    titulo:       Optional[str]  = None
    url_afiliado: Optional[str]  = None
    expirado:     Optional[bool] = None

class BulkDeleteDealsBody(BaseModel):
    deal_ids: list[str]

class RegisterBody(BaseModel):
    email:    str
    password: str
    name:     str = ""

class EmailLoginBody(BaseModel):
    email:    str
    password: str

class NewsletterBody(BaseModel):
    subscribed: bool


class CommentBody(BaseModel):
    content: str


class BlogPostBody(BaseModel):
    slug:             str
    titulo:           str
    resumen:          str = ""
    contenido:        str = ""
    imagen_url:       str = ""
    publicado:        bool = False
    meta_description: str = ""
    tags:             str = ""
    og_title:         str = ""
    schema_type:      str = "Article"


# ══════════════════════════════════════════════════════════════════════════════
# ENDPOINTS PÚBLICOS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/health")
def health():
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}


# Columnas de una oferta tal como las sirve /api/deals (las usa también /api/deals/del-dia).
_DEAL_COLUMNAS = """
            rowid,
            deal_id         AS id,
            titulo,
            tienda,
            tipo,
            precio          AS precio_actual,
            precio_original,
            descuento_pct,
            imagen_url,
            url_afiliado    AS url_affiliate,
            precio_wallapop,
            beneficio_neto,
            razonamiento,
            COALESCE(votes_up,       0) AS votes_up,
            COALESCE(votes_down,     0) AS votes_down,
            COALESCE(categoria,     '') AS categoria,
            COALESCE(pros,        '[]') AS pros,
            COALESCE(contras,     '[]') AS contras,
            COALESCE(flags_expirado, 0) AS flags_expirado,
            COALESCE(expirado,       0) AS expirado,
            COALESCE(deal_score,     0) AS deal_score,
            COALESCE(hook,          '') AS hook,
            COALESCE(social_context,'') AS social_context,
            COALESCE(emotional_tags,'[]') AS emotional_tags,
            COALESCE(stock_qty,      0) AS stock_qty,
            COALESCE(pocas_unidades,'') AS pocas_unidades,
            COALESCE(tallas,        '') AS tallas,
            precio_actualizado_en,
            precio_publicado,
            precio_verificado,
            precio_verificado_en,
            COALESCE(mas_rebajado,   0) AS mas_rebajado,
            publicado_en    AS timestamp,
            (SELECT COUNT(*) FROM deal_comments WHERE deal_id = deals_publicados.deal_id) AS comment_count
"""


@app.get("/api/deals")
def get_deals(
    limit:     int = Query(default=50, ge=1, le=500),
    offset:    int = Query(default=0,  ge=0),
    tipo:      Optional[str]   = Query(default=None, description="OFERTA | ARBITRAJE"),
    tienda:    Optional[str]   = Query(default=None),
    categoria: Optional[str]   = Query(default=None),
    max_price: Optional[float] = Query(default=None, ge=0, description="Filtra deals con precio <= max_price (€)"),
    estado:    Optional[str]   = Query(default=None, description="vivas | expiradas"),
):
    """Devuelve deals publicados ordenados del más reciente al más antiguo."""
    where_clauses, params = [], []
    # Catálogo COMPLETO, sin ventana temporal: el número que anunciamos ("N ofertas
    # verificadas") tiene que corresponderse con lo que se puede ver de verdad.
    # Antes se cortaba a 30 días, así que la web decía 3.302 mientras el histórico
    # era 5.621 y esas 2.319 no había forma de alcanzarlas. Van ordenadas de más
    # reciente a más antigua, así que lo viejo queda al final del scroll.
    if tipo:
        where_clauses.append("tipo = ?"); params.append(tipo.upper())
    if tienda:
        where_clauses.append("tienda = ?"); params.append(tienda)
    if categoria:
        where_clauses.append("categoria = ?"); params.append(categoria.lower())
    if max_price is not None:
        where_clauses.append("precio <= ?"); params.append(max_price)
    # Con un filtro, la web baja primero solo lo vivo (~2.500) y deja lo expirado
    # (~15.000) para el final del scroll: bajarlo todo eran ~90 peticiones (9-dic-2026).
    if estado == "vivas":
        where_clauses.append("COALESCE(expirado,0) = 0")
    elif estado == "expiradas":
        where_clauses.append("COALESCE(expirado,0) = 1")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sql = f"""
        SELECT
{_DEAL_COLUMNAS}        FROM deals_publicados
        {where_sql}
        ORDER BY publicado_en DESC
        LIMIT ? OFFSET ?
    """
    params += [limit, offset]

    with _get_db() as con:
        rows = con.execute(sql, params).fetchall()

    deals = [_normalize_deal_row(r) for r in rows]
    return JSONResponse(content=deals)


@app.get("/api/deals/buscar")
def buscar_deals(q: str = Query(default="", max_length=80),
                 limit: int = Query(default=30, ge=1, le=60)):
    """Busca en TODO el catálogo, incluidos los expirados.

    El buscador de la web era client-side sobre los 600 deals más recientes, así
    que dos cosas quedaban fuera: lo publicado hace tiempo (hay 4.900 vivos) y
    todo lo expirado, porque /api/deals filtra expirado=0. Buscar «zig dynamica»
    no daba nada aunque el producto estuviera publicado el 11 de agosto.

    Los expirados salen marcados: quien busca un producto concreto quiere saber
    que existió y a qué precio, aunque la oferta ya no valga."""
    q = (q or "").strip()
    if len(q) < 2:
        return JSONResponse(content=[])
    # Cada palabra debe aparecer en el título: "zig dynamica" encuentra
    # "Zig Dynamica 6 ZapatillasHombre" aunque el orden no sea el mismo.
    palabras = [p for p in _re.split(r"\s+", q) if p][:6]
    cond = " AND ".join(["lower(titulo) LIKE ?"] * len(palabras))
    params = [f"%{p.lower()}%" for p in palabras]
    sql = f"""
        SELECT deal_id AS id, titulo, tienda, tipo,
               precio AS precio_actual, precio_original, descuento_pct, imagen_url,
               url_afiliado AS url_affiliate,
               COALESCE(categoria,'') AS categoria,
               COALESCE(votes_up,0) AS votes_up, COALESCE(votes_down,0) AS votes_down,
               COALESCE(expirado,0) AS expirado,
               COALESCE(pocas_unidades,'') AS pocas_unidades,
               COALESCE(tallas,'') AS tallas,
               publicado_en AS timestamp
        FROM deals_publicados
        WHERE {cond}
        ORDER BY COALESCE(expirado,0) ASC, publicado_en DESC
        LIMIT ?
    """
    try:
        with _get_db() as con:
            rows = con.execute(sql, params + [limit]).fetchall()
    except Exception as e:
        print(f"⚠️  buscar_deals: {e}")
        return JSONResponse(content=[])
    return JSONResponse(content=[_normalize_deal_row(r) for r in rows])


# ── Normalizer compartido entre /api/deals y /api/sections/* ──────────────────

def _normalize_deal_row(r) -> dict:
    """Convierte una fila sqlite en dict normalizado para el frontend."""
    d = dict(r)
    d["precio_actual"]   = d.get("precio_actual")   or 0.0
    d["precio_original"] = d.get("precio_original") or 0.0
    d["descuento_pct"]   = d.get("descuento_pct")   or 0
    d["precio_wallapop"] = d.get("precio_wallapop") or 0.0
    d["beneficio_neto"]  = d.get("beneficio_neto")  or 0.0
    d["imagen_url"]      = d.get("imagen_url")       or ""
    d["razonamiento"]    = d.get("razonamiento")     or ""
    d["votes_up"]        = d.get("votes_up")         or 0
    d["votes_down"]      = d.get("votes_down")       or 0
    d["categoria"]       = d.get("categoria")        or ""
    d["flags_expirado"]  = int(d.get("flags_expirado", 0) or 0)
    d["expirado"]        = bool(d.get("expirado", 0))
    d["comment_count"]   = int(d.get("comment_count", 0) or 0)
    d["deal_score"]      = int(d.get("deal_score", 0) or 0)
    d["hook"]            = d.get("hook")             or ""
    d["social_context"]  = d.get("social_context")   or ""
    try:    d["pros"]    = json.loads(d.get("pros")    or "[]")
    except: d["pros"]    = []
    try:    d["contras"] = json.loads(d.get("contras") or "[]")
    except: d["contras"] = []
    try:    d["emotional_tags"] = json.loads(d.get("emotional_tags") or "[]")
    except: d["emotional_tags"] = []
    d["stock_qty"]            = int(d.get("stock_qty", 0) or 0)
    d["pocas_unidades"]       = d.get("pocas_unidades") or ""
    d["tallas"]               = d.get("tallas") or ""
    d["precio_actualizado_en"] = d.get("precio_actualizado_en") or None
    # Verificación 3/7d: precio del 1er descuento, último precio verificado, flag rebajado
    d["precio_publicado"]      = d.get("precio_publicado")  or 0.0
    d["precio_verificado"]     = d.get("precio_verificado") or 0.0
    d["precio_verificado_en"]  = d.get("precio_verificado_en") or None
    d["mas_rebajado"]          = bool(d.get("mas_rebajado", 0))
    return d


# ══════════════════════════════════════════════════════════════════════════════
# DISCOVERY — secciones por emoción
# ══════════════════════════════════════════════════════════════════════════════

_SECTION_QUERIES = {
    # 🔥 Explotando hoy — top deal_score últimas 48h
    "trending": """
        SELECT *, publicado_en AS timestamp, deal_id AS id, precio AS precio_actual,
               url_afiliado AS url_affiliate,
               (SELECT COUNT(*) FROM deal_comments WHERE deal_id = deals_publicados.deal_id) AS comment_count
        FROM deals_publicados
        WHERE publicado_en >= datetime('now', '-2 days')
          AND COALESCE(expirado, 0) = 0
        ORDER BY deal_score DESC, publicado_en DESC
        LIMIT ?
    """,
    # 👀 Joyas ocultas — alto descuento + low score (marcas poco conocidas)
    "hidden-gems": """
        SELECT *, publicado_en AS timestamp, deal_id AS id, precio AS precio_actual,
               url_afiliado AS url_affiliate,
               (SELECT COUNT(*) FROM deal_comments WHERE deal_id = deals_publicados.deal_id) AS comment_count
        FROM deals_publicados
        WHERE publicado_en >= datetime('now', '-4 days')
          AND COALESCE(expirado, 0) = 0
          AND descuento_pct >= 50
          AND emotional_tags LIKE '%Hidden Gem%'
        ORDER BY descuento_pct DESC, publicado_en DESC
        LIMIT ?
    """,
    # 🧠 Compras inteligentes — ARBITRAJE con margen real
    "smart-buy": """
        SELECT *, publicado_en AS timestamp, deal_id AS id, precio AS precio_actual,
               url_afiliado AS url_affiliate,
               (SELECT COUNT(*) FROM deal_comments WHERE deal_id = deals_publicados.deal_id) AS comment_count
        FROM deals_publicados
        WHERE publicado_en >= datetime('now', '-4 days')
          AND COALESCE(expirado, 0) = 0
          AND tipo = 'ARBITRAJE'
          AND beneficio_neto >= 25
        ORDER BY beneficio_neto DESC, publicado_en DESC
        LIMIT ?
    """,
    # 📈 Viral — más clicks últimos 3 días
    "viral": """
        SELECT d.*, d.publicado_en AS timestamp, d.deal_id AS id, d.precio AS precio_actual,
               d.url_afiliado AS url_affiliate,
               (SELECT COUNT(*) FROM deal_comments WHERE deal_id = d.deal_id) AS comment_count,
               COUNT(c.id) AS clicks_recientes
        FROM deals_publicados d
        LEFT JOIN clicks c ON c.deal_id = d.deal_id
                          AND c.ts >= datetime('now', '-3 days')
        WHERE d.publicado_en >= datetime('now', '-7 days')
          AND COALESCE(d.expirado, 0) = 0
        GROUP BY d.deal_id
        HAVING clicks_recientes > 0
        ORDER BY clicks_recientes DESC, d.deal_score DESC
        LIMIT ?
    """,
}


@app.get("/api/sections/{name}")
def get_section(name: str, limit: int = Query(default=12, ge=1, le=50)):
    """
    Devuelve deals para una sección del feed de discovery.
    Secciones: trending | hidden-gems | smart-buy | viral
    """
    sql = _SECTION_QUERIES.get(name)
    if not sql:
        return JSONResponse(
            status_code=404,
            content={"error": f"sección desconocida — disponibles: {list(_SECTION_QUERIES)}"},
        )
    with _get_db() as con:
        rows = con.execute(sql, (limit,)).fetchall()
    return JSONResponse(content=[_normalize_deal_row(r) for r in rows])


@app.get("/api/deals/count")
def get_count():
    """
    `total` e `historico` son ya el MISMO número: el catálogo dejó de recortarse a
    30 días para que la cifra que anunciamos sea la que de verdad se puede navegar.
    Se mantienen las dos claves para no romper a quien ya consuma este endpoint.
    """
    with _get_db() as con:
        total = con.execute("SELECT COUNT(*) FROM deals_publicados").fetchone()[0]
        historico = total
        desde = con.execute("SELECT MIN(publicado_en) FROM deals_publicados").fetchone()[0] or ""
        vivas = con.execute("SELECT COUNT(*) FROM deals_publicados WHERE COALESCE(expirado,0) = 0").fetchone()[0]
    return {"total": total, "historico": historico, "vivas": vivas, "desde": desde[:10]}


# ── Escaparate de Navidad: juguetes y videojuegos para regalar ─────────────────
# La home trae las 120-300 ofertas más recientes y ahí apenas hay juguetes, así
# que el banner de Navidad pide los suyos aparte. Mismo criterio que el banner de
# Black Friday: vivas, ≥40% y con foto. Juguete por MARCA o tipo de producto, nunca
# por "niño/kids": eso trae botas y chaquetas infantiles de Esdemarca.
_NAV_JUGUETE = _re.compile(
    r"\blego\b|playmobil|hasbro|mattel|hot wheels|barbie|juguete|\bfunko\b|\bnerf\b|"
    r"juego de mesa|juego de cartas|juego para \d|puzzle|puzle|scalextric|teledirigid|"
    r"radiocontrol|play-?doh|monopoly|cluedo|jenga|vtech|fisher.?price|clementoni|"
    r"\beduca\b|ravensburger|cefatoys|famosa|pinypon|nenuco|bandai|peluche|super soaker|"
    r"pok[eé]mon|jurassic world|\bmu[ñn]ecas?\b", _re.I)     # \b: "Reposamuñecas" no es una muñeca
_NAV_VIDEOJUEGO = _re.compile(
    r"^(?:juego\s+)?(?:nintendo switch|switch 2|ps5|ps4|playstation|xbox)\b|"
    r"^[\w'’ ]{1,20}\s+-\s+(?:nintendo switch|switch 2|ps[45]|playstation|xbox)\b|"
    r"\b(?:nintendo switch|switch 2|ps5|xbox series)\b.*(?:juego|edici[oó]n|c[oó]digo|game key)|"
    r"\bconsola\b|\bmando\b.*(?:ps5|xbox|switch|dualsense)|dualsense", _re.I)
_NAV_NO = _re.compile(
    r"abrigo|chaqueta|parka|jersey|\bbotas?\b|zapat|sneaker|camiseta|sudadera|chaleco|pijama|"
    r"gorro|felpudo|calcet|vestido|pantal|alfombra|tarjeta de expansi|auricular|fire tv|disco duro|\bhdd\b|game drive|"
    r"muñeca\b.*(?:reloj|fc\b)|en la muñeca|\bvichy\b(?!.*barbie)", _re.I)


# Pestañas de Moda, Tecnología y Deportes: solo lo que tiene sentido REGALAR. Por
# tipo de producto, no por categoría: "tecnología" también son cables, tóner y
# fuentes de alimentación, y "deportes" son cámaras de bici y cinta de manillar.
_NAV_REGALO = {
    "tecnologia": _re.compile(
        r"auricular|airpods|cascos|\bbuds\b|smartwatch|reloj inteligente|\bwatch\b|pulsera de actividad|"
        r"fitbit|amazfit|altavoz|barra de sonido|soundbar|tocadiscos|tablet|\bipad\b|kindle|e-?reader|"
        r"c[aá]mara|gopro|\bdron|instax|consola|\bmando\b|teclado|rat[oó]n|gaming|proyector|"
        r"televisor|smart ?tv|\btv\b|monitor|fire tv|chromecast|echo (?:dot|show|pop)|"
        r"port[aá]til|smartphone|iphone|galaxy|robot aspirador|cepillo el[eé]ctrico", _re.I),
    "moda": _re.compile(
        r"zapatilla|sneaker|bolso|mochila|bandolera|cartera|monedero|\breloj\b|gafas de sol|"
        r"perfume|eau de|colonia|parfum|bufanda|guantes|gorro|cintur[oó]n|sudadera|jersey|"
        r"jers[eé]i|c[aá]rdigan|chaqueta|abrigo|plum[ií]fero|parka|cazadora|chaquet[oó]n|"
        r"\bbotas?\b|botines?|bot[ií]n", _re.I),
    "deportes": _re.compile(
        r"running|\btrail\b|correr|p[aá]del|\bpala\b|raqueta|tenis|garmin|polar\b|suunto|coros|"
        r"forerunner|fenix|puls[oó]metro|mochila|trekking|monta[ñn]a|senderismo|forro polar|"
        r"plum[ií]fero|gore-?tex|softshell|chaqueta|frontal|saco de dormir|tienda de campa|"
        r"casco|bicicleta|\bbici\b|ciclismo|maillot|culotte|mancuerna|kettlebell|esterilla|yoga|"
        r"pesas|fitness|f[uú]tbol|bal[oó]n|esqu[ií]|snowboard|zapatilla", _re.I),
}
_NAV_REGALO_NO = {
    "tecnologia": _re.compile(
        r"funda|\bcable|cargador|adaptador|protector|soporte|t[oó]ner|cartucho|recambio|"
        r"disco duro|\bssd\b|\bhdd\b|memoria|tarjeta|placa base|fuente de alim|ventilador|"
        r"disipador|\bswitch\b(?!.*nintendo)|router|repetidor|antena|licencia|software|"
        r"\bkvm\b|rack|bater[ií]a de repuesto|felpudo|alfombrilla|correa", _re.I),
    "moda": _re.compile(r"calcet|braga|calzoncillo|boxer|sujetador|pijama|ba[ñn]ador|bikini|"
                        r"plantilla|cordones", _re.I),
    "deportes": _re.compile(r"calcet|cordones|plantilla|recambio|tornillo|c[aá]mara de aire|"
                            r"\bparche|cinta de manillar|pastillas? de freno|cubierta|"
                            r"cadena|pi[ñn][oó]n|buje|radio\b|tubeless|grasa|lubric", _re.I),
}
_NAV_CATS = {"tecnologia": {"tecnologia"}, "moda": {"moda", "calzado"},
             "deportes": {"deportes", "calzado"}}
_NAV_TIENDAS_DEPORTE = {"Barrabes", "Decathlon", "Mammoth Bikes", "PrivateSportShop",
                        "Padel Market", "Adidas", "Bikila", "Deporte Outlet", "Foot Locker"}
_NAV_TOPE_TIENDA = 60     # Esdemarca tiene 8.000 vivas: que no se coma la pestaña de Moda


# Prueba de vida para el banner (3-dic-2026): enseñaba ofertas de hace 30-150 días que
# en la tienda ya no existían (227 de 477 en Deportes pasaban del mes). Solo sale lo
# publicado en las últimas _NAV_VIVA_H horas (el pipeline acaba de verlo en su feed) o lo
# que un precio real de las últimas _NAV_VIVA_H horas confirma vivo (`vivo_confirmado_en`,
# que pone `_verificar_navidad` cada 3 h sobre los candidatos de las 4 pestañas).
_NAV_VIVA_H = 48
_NAV_VERIF_POR_TEMA = 400      # candidatos sin confirmar que se revisan por pestaña y pasada (solo BD y caché del feed)


def _navidad_filas() -> list:
    with _get_db() as con:
        return con.execute("""
            SELECT deal_id AS id, titulo, tienda, tipo,
                   precio AS precio_actual, precio_original, descuento_pct, imagen_url,
                   url_afiliado AS url_affiliate,
                   COALESCE(categoria,'') AS categoria,
                   COALESCE(deal_score,0) AS deal_score,
                   COALESCE(expirado,0) AS expirado,
                   publicado_en AS timestamp, vivo_confirmado_en
            FROM deals_publicados
            WHERE COALESCE(expirado,0) = 0 AND descuento_pct >= 40 AND precio > 0
              AND COALESCE(imagen_url,'') != ''
            ORDER BY deal_score DESC, publicado_en DESC
        """).fetchall()


def _navidad_viva(r, limite: str) -> bool:
    return (r["timestamp"] or "") >= limite or (r["vivo_confirmado_en"] or "") >= limite


def _navidad_lista(tema: str, rows: list, solo_vivas: bool = True) -> list:
    """[(fila, tipo)] de la pestaña, en orden. solo_vivas=False: todos los candidatos
    (para verificarlos), sin tope por tienda ni quitar repetidas."""
    limite = (datetime.now(timezone.utc) - timedelta(hours=_NAV_VIVA_H)).isoformat()
    out, por_tienda, vistos = [], {}, set()
    for r in rows:
        t = r["titulo"] or ""
        if tema == "juguetes":
            if _NAV_NO.search(t) or r["categoria"] == "mascotas":
                continue     # "Árbol rascador con juguetes para gatos" no es un juguete
            # Videojuego primero: "Nintendo Switch LEGO Ninjago" es un videojuego, no un LEGO
            tipo = "videojuego" if _NAV_VIDEOJUEGO.search(t) else ("juguete" if _NAV_JUGUETE.search(t) else None)
            if not tipo:
                continue
        else:
            cat_ok = r["categoria"] in _NAV_CATS[tema] or (
                tema == "deportes" and r["tienda"] in _NAV_TIENDAS_DEPORTE)
            if tema == "moda" and r["tienda"] in _NAV_TIENDAS_DEPORTE and r["categoria"] != "moda":
                cat_ok = False   # una zapatilla de running de Barrabes es deporte, no moda
            if not (cat_ok or (tema == "tecnologia" and _NAV_REGALO[tema].search(t))):
                continue
            if not _NAV_REGALO[tema].search(t) or _NAV_REGALO_NO[tema].search(t):
                continue
            if tema == "tecnologia" and _NAV_JUGUETE.search(t):
                continue
            tipo = tema
        if solo_vivas:
            if not _navidad_viva(r, limite):
                continue
            # El mismo producto republicado (Esdemarca: un jersey 4 veces) sale una vez
            clave = (r["tienda"], _re.sub(r"[^a-z0-9]", "", t.lower())[:60])
            if clave in vistos:
                continue
            if tema != "juguetes":
                n = por_tienda.get(r["tienda"], 0)
                if n >= _NAV_TOPE_TIENDA:
                    continue
                por_tienda[r["tienda"]] = n + 1
            vistos.add(clave)
        out.append((r, tipo))
    return out


@app.get("/api/deals/navidad")
def deals_navidad(tema: str = Query(default="juguetes")):
    """Escaparate de regalos de Navidad. tema = juguetes (juguetes + videojuegos),
    tecnologia, moda o deportes. Vivas, ≥40%, con foto y con prueba de vida reciente."""
    tema = tema if tema in ("juguetes", "tecnologia", "moda", "deportes") else "juguetes"
    try:
        rows = _navidad_filas()
    except Exception as e:
        print(f"⚠️  deals_navidad: {e}")
        return JSONResponse(content=[])
    out = []
    for r, tipo in _navidad_lista(tema, rows):
        d = _normalize_deal_row({k: r[k] for k in r.keys() if k != "vivo_confirmado_en"})
        d["regalo"] = tipo
        out.append(d)
    return JSONResponse(content=out, headers={"Cache-Control": "public, max-age=600"})


def _verificar_navidad() -> dict:
    """Prueba de vida de TODAS las ofertas vivas (antes solo los candidatos del banner de
    Navidad): precio de hoy en el feed de su tienda (Tradedoubler, AWIN, Esdemarca,
    Decathlon) o en el histórico de las últimas _NAV_VIVA_H horas. Sin abrir webs. Deja
    `vivo_confirmado_en`, que exigen el banner y el asistente de regalos; lo que suba de
    precio o el feed dé por agotado, se expira. Lo que no tiene precio legible solo queda
    sin confirmar."""
    cuenta = {"expirado": 0, "subio": 0, "bajo": 0, "igual": 0, "sin_dato": 0}
    ahora = datetime.now(timezone.utc)
    limite_conf = (ahora - timedelta(hours=20)).isoformat()
    dias = max(1, _NAV_VIVA_H // 24)
    t0 = time.time()
    with _get_db() as con:
        filas = con.execute(
            "SELECT deal_id, titulo, tienda, url_afiliado, precio, precio_publicado, precio_original, "
            "descuento_pct, hist_pid FROM deals_publicados WHERE COALESCE(expirado,0) = 0 AND precio > 0 "
            "AND (vivo_confirmado_en IS NULL OR vivo_confirmado_en < ?) "
            "ORDER BY deal_score DESC, publicado_en DESC", (limite_conf,)).fetchall()
        for i, r in enumerate(filas):
            try:
                cuenta[_revisar_vigente(con, dict(r), web=False, dias=dias)] += 1
            except Exception as e:
                print(f"⚠️ prueba de vida {r['deal_id'][:8]}: {e}")
            if i % 200 == 199:
                con.commit()
        con.commit()
    if filas:
        print(f"🫀 Prueba de vida: {len(filas)} ofertas en {time.time() - t0:.0f} s — {cuenta}")
    return cuenta


# ── Oferta del día (10-dic-2026) ──────────────────────────────────────────────
# Antes la elegía cada navegador entre lo que tuviera cargado: la de MAYOR DESCUENTO de
# las últimas 24 h, sin mirar nada más. Salía un maletín para armas largas de caza
# (−60 %) por delante de unos Sony WH-CH720N. Ahora aquí se ordenan por ATRACTIVO las
# ofertas vivas y confirmadas, y el navegador sortea una entre las primeras: sigue siendo
# una por navegador y día (index.html, getDealOfDay).
_DIA_TOP = 24                      # candidatas que se mandan (el navegador sortea entre las 8 primeras)
_DIA_TOPE_TIENDA = 4               # variedad: que Foot Locker no llene la lista con tallas sueltas
_DIA_TIENDAS_NO = {"Esdemarca", "Desigual"}     # outlet permanente: no aportan a la portada
_DIA_PRECIO_MIN = 25.0
# Nichos que casi nadie compra y productos que no se lucen como destacado
_DIA_NICHO = _re.compile(
    r"\barmas?\b|rifle|escopeta|carabina|\bcaza\b|tiro deportivo|munici[oó]n|solognac|"
    r"\bpesca\b|caperlan|\bcarretes?\b|señuelo|equitaci[oó]n|fouganza|"
    r"\b(?:body|bodies|pelele|ranita|patucos?|babero|primera puesta)\b|"
    r"\bbeb[eé]s?\b.{0,40}(?:camiseta|pantal|vestido|chaqueta|pijama|conjunto|legging|sudadera|jersey)|"
    r"(?:camiseta|pantal|vestido|chaqueta|pijama|conjunto|legging|sudadera|jersey).{0,40}\bbeb[eé]s?\b|"
    r"(?:recambios?|repuestos?)\s+(?:para|compatibles?|de)\b|^(?:\w+\s+){0,2}(?:recambios?|repuestos?)\b|"
    r"filtros? de|cartucho|t[oó]ner|\btinta\b|neum[aá]tico|aceite (?:de )?motor|bater[ií]a de coche|"
    r"bolsas? de aspirador|pienso|arena para|hal[oó]gena|bombilla|kit de uni[oó]n|adaptador|\bcable\b|"
    r"\bfunda\b|protector de pantalla|carcasa|tornill|abrazadera|manguera|\bpieza\b|accesorios? (?:para|de)|"
    r"incontinencia|pa[ñn]al|compresas|ortop[eé]d|preservativ|lubricante", _re.I)
_dia_cache = {"ts": 0.0, "datos": None, "pesos_ts": 0.0, "pesos": {}}


def _dia_pesos_categoria() -> dict:
    """Peso de cada categoría según los clics de PERSONAS a ofertas en 30 días (sin bots,
    sin el panel ni las IP de prueba). 1 la más pulsada; 0,4 una sin clics. La raíz suaviza:
    con 62 clics a tecnología y 2 a juguetes, juguetes queda en 0,5 y no en 0,03."""
    if _dia_cache["pesos"] and time.time() - _dia_cache["pesos_ts"] < 6 * 3600:
        return _dia_cache["pesos"]
    desde = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cuenta: dict = {}
    with _get_db() as con:
        try:
            ips_test = {r[0] for r in con.execute("SELECT ip FROM ips_test")}
        except sqlite3.OperationalError:
            ips_test = set()
        for ip, ua, admin, cat in con.execute(
                "SELECT c.ip, c.user_agent, c.admin, d.categoria FROM clicks c "
                "JOIN deals_publicados d ON d.deal_id = c.deal_id WHERE c.ts >= ?", (desde,)):
            if admin or ip in ips_test or _es_bot(ip, ua):
                continue
            cuenta[cat or ""] = cuenta.get(cat or "", 0) + 1
    mx = max(cuenta.values()) if cuenta else 0
    pesos = {c: 0.4 + 0.6 * (n / mx) ** 0.5 for c, n in cuenta.items()} if mx else {}
    _dia_cache.update(pesos=pesos, pesos_ts=time.time())
    return pesos


def _dia_atractivo(r, pesos: dict) -> float:
    """Nota del pipeline + descuento + ahorro en € (con tope: una tele de 5.000 € no debe
    ganar solo por ahorrar mucho), todo por el peso de su categoría."""
    import math
    ahorro = max(0.0, (r["precio_original"] or 0) - (r["precio"] or 0))
    base = (r["deal_score"] or 0) + 0.4 * (r["descuento_pct"] or 0) + 6 * math.log2(1 + min(ahorro, 150) / 20)
    return pesos.get(r["categoria"] or "", 0.4) * base


def _dia_familia(titulo: str) -> str:
    """Mismo modelo en otra talla o color = la misma candidata."""
    t = _re.sub(r"\s*-\s*(?:talla|negro|blanco|gris|rojo|azul|verde|rosa|beige|marr[oó]n|morado|"
                r"amarillo|naranja|p[uú]rpura).*$", "", (titulo or "").lower())
    return " ".join(t.split()[:4])


@app.get("/api/deals/del-dia")
def get_deals_del_dia():
    """Candidatas a «Oferta del día», de más a menos atractiva. Solo ofertas vivas y
    confirmadas (publicadas o con precio real visto en las últimas _NAV_VIVA_H horas),
    de ≥25 €, con foto, sin tiendas outlet ni nichos (`_DIA_NICHO`)."""
    if _dia_cache["datos"] is not None and time.time() - _dia_cache["ts"] < 600:
        return JSONResponse(content=_dia_cache["datos"])
    limite = (datetime.now(timezone.utc) - timedelta(hours=_NAV_VIVA_H)).isoformat()
    pesos = _dia_pesos_categoria()
    with _get_db() as con:
        filas = con.execute(
            "SELECT deal_id, titulo, tienda, precio, precio_original, descuento_pct, deal_score, categoria "
            "FROM deals_publicados WHERE COALESCE(expirado,0) = 0 AND precio >= ? "
            "AND COALESCE(imagen_url,'') != '' AND (publicado_en >= ? OR vivo_confirmado_en >= ?)",
            (_DIA_PRECIO_MIN, limite, limite)).fetchall()
        orden = sorted((r for r in filas
                        if r["tienda"] not in _DIA_TIENDAS_NO and not _DIA_NICHO.search(r["titulo"] or "")),
                       key=lambda r: _dia_atractivo(r, pesos), reverse=True)
        ids, por_tienda, familias = [], {}, set()
        for r in orden:
            fam = _dia_familia(r["titulo"])
            if fam in familias or por_tienda.get(r["tienda"], 0) >= _DIA_TOPE_TIENDA:
                continue
            familias.add(fam)
            por_tienda[r["tienda"]] = por_tienda.get(r["tienda"], 0) + 1
            ids.append(r["deal_id"])
            if len(ids) >= _DIA_TOP:
                break
        if ids:
            rows = con.execute(
                f"SELECT {_DEAL_COLUMNAS} FROM deals_publicados WHERE deal_id IN ({','.join('?' * len(ids))})",
                ids).fetchall()
        else:
            rows = []
    por_id = {r["id"]: _normalize_deal_row(r) for r in rows}
    datos = [por_id[i] for i in ids if i in por_id]
    _dia_cache.update(datos=datos, ts=time.time())
    return JSONResponse(content=datos)


@app.get("/api/deals/indice")
def get_deals_indice():
    """Índice LIGERO de todo el catálogo para contar en el cliente.

    El contador del botón "Ver ofertas" del panel de Filtros tiene que aplicar las
    MISMAS reglas que el listado (categorías y subcategorías por regex sobre el
    título, en index.html), así que el recuento se hace en el navegador. Para eso
    basta con 4 campos por oferta (sin el id: son 32 caracteres
    aleatorios que no comprimen y para contar no hacen falta) en vez de los ~35 de /api/deals: ~16k filas en
    ~2 MB crudos, unos 400 KB con gzip, y solo se pide al abrir el panel.
    """
    with _get_db() as con:
        rows = con.execute(
            "SELECT titulo, tienda, precio, COALESCE(categoria, ''), COALESCE(expirado, 0) "
            "FROM deals_publicados ORDER BY publicado_en DESC").fetchall()
    # `expirado` (0/1): el panel tiene "Ocultar ofertas expiradas" y el contador debe saberlo
    return JSONResponse(
        content={"campos": ["titulo", "tienda", "precio_actual", "categoria", "expirado"],
                 "filas": [[r[0] or "", r[1] or "", r[2] or 0.0, r[3] or "", r[4] or 0] for r in rows]},
        headers={"Cache-Control": "public, max-age=300"})


@app.get("/api/deals/tiendas")
def get_tiendas():
    """Tiendas con ofertas publicadas y cuántas tiene cada una.

    Para el panel de Filtros de la web: antes la lista salía de una constante del
    HTML (`_KNOWN_STORES`) más una muestra de 500 ofertas, y cualquier tienda que no
    estuviera en ninguna de las dos no aparecía (The Beauty Corner, Roxy, Braun y
    Suunto, nov-2026). Con esto la lista es siempre la real.
    """
    with _get_db() as con:
        # Solo tiendas con ofertas VIVAS: contar también las expiradas dejaba en el
        # filtro tiendas muertas (Barrabes, Mammoth, PcComponentes) que al elegirlas
        # daban una lista vacía o de ofertas de hace meses (1-dic-2026).
        rows = con.execute(
            "SELECT tienda, COUNT(*) FROM deals_publicados "
            "WHERE tienda IS NOT NULL AND tienda != '' AND COALESCE(expirado,0) = 0 "
            "GROUP BY tienda ORDER BY COUNT(*) DESC"
        ).fetchall()
    return JSONResponse(
        content=[{"tienda": t, "n": n} for t, n in rows],
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/api/promociones")
def get_promociones(limit: int = Query(default=40, ge=1, le=500)):
    """Promos/cupones de tienda VIGENTES HOY (AWIN + Tradedoubler), con código primero.

    El filtro va por fecha, no por el `estado` guardado: un cupón que empieza el día 16
    está en la tabla desde antes y se vuelve válido solo, sin depender de que el pipeline
    lo vuelva a capturar. Publicar uno que aún no ha empezado manda al usuario a una
    tienda donde el código todavía no funciona.

    /cupones pide limit=500 (tiene buscador por tienda y necesita la lista entera):
    con el tope antiguo de 40 se quedaban fuera 5 de 45 cupones vigentes (nov-2026).
    """
    try:
        ahora = datetime.now(timezone.utc).isoformat()
        with _get_db() as con:
            rows = con.execute(
                "SELECT promo_id, tienda, titulo, descripcion, codigo, url, start_date, end_date, estado "
                "FROM promociones "
                "WHERE retirada_en IS NULL "
                "  AND (end_date   = '' OR end_date   >= ?) "
                "  AND (start_date = '' OR start_date <= ?) "
                "ORDER BY (codigo != '') DESC, tienda, capturada_en DESC "
                "LIMIT ?",
                (ahora, ahora, limit),
            ).fetchall()
    except Exception:
        return JSONResponse(content=[])
    return JSONResponse(content=[dict(r) for r in rows])


@app.get("/api/price-history/{asin}")
def get_price_history(asin: str):
    with _get_db() as con:
        rows = con.execute(
            "SELECT fecha, precio, precio_original FROM price_history "
            "WHERE asin = ? ORDER BY fecha ASC",
            (asin,)
        ).fetchall()
    return JSONResponse(content=[dict(r) for r in rows])


_VITRINA_CACHE: dict = {"ts": 0.0, "n": 0, "data": []}


@app.get("/api/deals/vitrina")
def get_deals_vitrina(n: int = Query(default=8, ge=1, le=12)):
    """Escaparate de la landing de redes: SOLO deals cuyo histórico demuestra el chollo.

    Un deal entra únicamente si, según NUESTRO `price_history` (nunca el "antes" del feed):
      · el precio de hoy es el mínimo registrado (±1 %)          → "más barato que nunca"
      · el último dato tiene ≤3 días                             → producto actualizado
      · hay ≥10 días observados                                  → el gráfico dice algo
      · un precio ≥5 % más alto fue el DOMINANTE (≥40 % de días) → la referencia no es un pico
      · y hoy está ≥40 % por debajo de esa referencia (mediana)  → flipazo de verdad
    Así el gráfico SIEMPRE acaba en su punto más bajo y el % sale del histórico.
    (Antes se elegía por deal_score: salían productos en su precio más ALTO o con
    la línea plana, y el −50 % era del cartel del feed.)
    """
    import statistics
    import time as _t
    if _VITRINA_CACHE["n"] == n and _t.time() - _VITRINA_CACHE["ts"] < 600:
        return JSONResponse(content=_VITRINA_CACHE["data"])

    hoy = datetime.now().date()
    with _get_db() as con:
        candidatos = con.execute("""
            SELECT deal_id AS id, hist_pid, titulo, tienda, precio AS precio_actual,
                   imagen_url, url_afiliado AS url_affiliate, deal_score
            FROM deals_publicados
            WHERE COALESCE(expirado, 0) = 0
              AND hist_pid IS NOT NULL AND hist_pid != ''
              AND url_afiliado IS NOT NULL AND url_afiliado != ''
            ORDER BY deal_score DESC
            LIMIT 2000
        """).fetchall()

        validos = []
        for row in candidatos:
            hist = con.execute(
                "SELECT fecha, precio FROM price_history WHERE asin = ? AND precio > 0 ORDER BY fecha ASC",
                (row["hist_pid"],),
            ).fetchall()
            if len(hist) < 10:
                continue
            try:
                ultimo = datetime.fromisoformat(hist[-1]["fecha"][:10]).date()
            except ValueError:
                continue
            if (hoy - ultimo).days > 3:
                continue
            precios = [h["precio"] for h in hist]
            ahora = precios[-1]
            if ahora > min(precios) * 1.01:
                continue
            altos = [p for p in precios if p > ahora * 1.05]
            if len(altos) < 0.4 * len(precios):
                continue
            ref = statistics.median(altos)
            desc = 1 - ahora / ref
            if desc < 0.40:
                continue
            # ¿Bate su mínimo o lo repite? Se mira el tramo final en que lleva a este
            # precio: si ANTES de ese tramo ya había estado igual de barato, lo repite.
            # Sin esto la card decía "nunca había estado tan barato" de un producto
            # que ya costaba eso el primer día que lo vimos.
            i = len(precios) - 1
            while i > 0 and precios[i - 1] <= ahora * 1.01:
                i -= 1
            primera_vez = all(p > ahora * 1.01 for p in precios[:i])
            paso = max(1, len(hist) // 30)
            serie = [{"fecha": h["fecha"][:10], "precio": h["precio"]} for h in hist[::paso]]
            if serie[-1]["fecha"] != hist[-1]["fecha"][:10]:
                serie.append({"fecha": hist[-1]["fecha"][:10], "precio": ahora})
            d = dict(row)
            d.update({
                "precio_actual": ahora,
                "precio_referencia": round(ref, 2),
                "descuento_real": round(desc * 100),
                "historico_desde": hist[0]["fecha"][:10],
                "minimo_desde": hist[i]["fecha"][:10],   # desde cuándo está a este precio
                "bate_minimo": primera_vez,               # True = nunca lo habíamos visto tan barato
                "historico": serie,
            })
            validos.append(d)

    # Mejores primero (descuento real), sin repetir marca y sin que una tienda copa todo.
    validos.sort(key=lambda d: (not d["bate_minimo"], -d["descuento_real"], -(d["deal_score"] or 0)))
    tope_tienda = max(3, -(-n * 6 // 10))   # ≤60 % de las cards por tienda
    elegidos, por_tienda, marcas = [], {}, set()
    # Se relaja por fases: primero el tope por tienda, y SOLO al final se permite
    # repetir marca (dos barras Panasonic seguidas parecen spam, no variedad).
    for fase in ("marca+tienda", "marca", "nada"):
        for d in validos:
            if len(elegidos) >= n:
                break
            if d in elegidos:
                continue
            marca = (d["titulo"] or "").split(" - ")[0].split()[0].lower() if d["titulo"] else ""
            if fase != "nada" and marca in marcas:
                continue
            if fase == "marca+tienda" and por_tienda.get(d["tienda"], 0) >= tope_tienda:
                continue
            elegidos.append(d)
            marcas.add(marca)
            por_tienda[d["tienda"]] = por_tienda.get(d["tienda"], 0) + 1

    _VITRINA_CACHE.update({"ts": _t.time(), "n": n, "data": elegidos})
    return JSONResponse(content=elegidos)


@app.post("/api/deals/{deal_id}/vote")
def vote_deal(deal_id: str, body: VoteBody):
    """Registra o retira un voto (up/down/remove). Anti-spam client-side via localStorage."""
    if body.direction not in ("up", "down", "remove"):
        return JSONResponse(status_code=400, content={"error": "direction must be 'up', 'down', or 'remove'"})
    with _get_db() as con:
        if body.direction == "remove":
            sql = "UPDATE deals_publicados SET votes_up = MAX(0, votes_up - 1) WHERE deal_id = ?"
        else:
            col = "votes_up" if body.direction == "up" else "votes_down"
            sql = f"UPDATE deals_publicados SET {col} = {col} + 1 WHERE deal_id = ?"
        updated = con.execute(sql, (deal_id,)).rowcount
        if updated == 0:
            return JSONResponse(status_code=404, content={"error": "deal not found"})
        con.commit()
        row = con.execute(
            "SELECT COALESCE(votes_up,0) AS votes_up, COALESCE(votes_down,0) AS votes_down "
            "FROM deals_publicados WHERE deal_id = ?",
            (deal_id,),
        ).fetchone()
    return {"votes_up": row["votes_up"], "votes_down": row["votes_down"]}


@app.get("/api/deals/{deal_id}/comments")
def get_comments(deal_id: str):
    """Lista de comentarios de un deal, orden cronológico."""
    with _get_db() as con:
        rows = con.execute(
            "SELECT id, user_name, user_avatar, content, created_at "
            "FROM deal_comments WHERE deal_id = ? ORDER BY created_at ASC",
            (deal_id,)
        ).fetchall()
    return JSONResponse(content=[dict(r) for r in rows])


@app.post("/api/deals/{deal_id}/comments")
def add_comment(deal_id: str, body: CommentBody, request: Request):
    """Añade un comentario. Requiere JWT de usuario."""
    user = _require_user(request)
    if not user:
        return JSONResponse(status_code=401, content={"error": "Debes iniciar sesión para comentar"})
    content = body.content.strip()
    if not content or len(content) > 500:
        return JSONResponse(status_code=400, content={"error": "El comentario debe tener entre 1 y 500 caracteres"})
    now = datetime.now(timezone.utc).isoformat()
    with _get_db() as con:
        cur = con.execute(
            "INSERT INTO deal_comments (deal_id, user_id, user_name, user_avatar, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (deal_id, user["sub"], user.get("name", ""), user.get("avatar", ""), content, now)
        )
        comment_id = cur.lastrowid
        con.commit()
    return {
        "id": comment_id,
        "user_name": user.get("name", ""),
        "user_avatar": user.get("avatar", ""),
        "content": content,
        "created_at": now,
    }


@app.post("/api/deals/{deal_id}/flag-expired")
def flag_expired(deal_id: str, request: Request):
    """
    Registra un voto de 'oferta expirada'.
    Anti-spam: mismo IP no puede flaggear el mismo deal más de una vez por hora.
    Con ≥1 flag verifica el precio sincrónicamente (timeout 5s) y devuelve
    el estado real al cliente para que marque la card inmediatamente si expiró.
    """
    ip       = request.client.host if request.client else "unknown"
    rate_key = f"{ip}:{deal_id}"
    now      = time.time()

    # Limpiar entradas antiguas + comprobar rate limit
    expired_keys = [k for k, v in _flag_rate_limit.items() if v <= now]
    for k in expired_keys:
        _flag_rate_limit.pop(k, None)

    if _flag_rate_limit.get(rate_key, 0) > now:
        return JSONResponse(status_code=429, content={"error": "Ya has reportado esta oferta recientemente"})

    _flag_rate_limit[rate_key] = now + _FLAG_COOLDOWN

    with _get_db() as con:
        row = con.execute(
            "SELECT titulo, url_afiliado, precio, flags_expirado, expirado "
            "FROM deals_publicados WHERE deal_id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            return JSONResponse(status_code=404, content={"error": "Deal no encontrado"})

        if row["expirado"]:
            return {"flags": row["flags_expirado"] or 0, "expirado": True}

        new_flags = (row["flags_expirado"] or 0) + 1
        con.execute(
            "UPDATE deals_publicados SET flags_expirado = ? WHERE deal_id = ?",
            (new_flags, deal_id),
        )
        con.commit()

    url_afiliado   = row["url_afiliado"] or ""
    titulo         = row["titulo"] or ""
    precio_stored  = float(row["precio"] or 0)

    # Verificar precio sincrónicamente — check de disponibilidad + subida de precio
    resultado = _check_price_expired(url_afiliado, precio_stored=precio_stored, timeout=5)

    if resultado is True:
        with _get_db() as con:
            con.execute(
                "UPDATE deals_publicados SET expirado = 1 WHERE deal_id = ?",
                (deal_id,),
            )
            con.commit()
        print(f"🔴 Deal marcado expirado (flag web): {titulo[:50]}")
        threading.Thread(
            target=_notify_admin_expiry, args=(deal_id, titulo, True), daemon=True
        ).start()
        return {"flags": new_flags, "expirado": True}

    # No verificable (resultado None): NO expirar con un solo flag.
    # Solo expira por consenso de varios reportes independientes (protocolo de revisión)
    # para evitar falsos expirados cuando la verificación falla (Cloudflare/CAPTCHA/JS redirect).
    if resultado is None and new_flags >= _FLAG_CONSENSUS_MIN:
        with _get_db() as con:
            con.execute(
                "UPDATE deals_publicados SET expirado = 1 WHERE deal_id = ?",
                (deal_id,),
            )
            con.commit()
        print(f"🔴 Deal marcado expirado (consenso {new_flags} flags): {titulo[:50]}")
        threading.Thread(
            target=_notify_admin_expiry, args=(deal_id, titulo, None), daemon=True
        ).start()
        return {"flags": new_flags, "expirado": True}

    # No confirmado todavía:
    #  - resultado False → precio verificado activo, sigue en el feed
    #  - resultado None con pocos flags → pendiente de consenso / revisión manual del admin
    if resultado is None:
        # Avisar al admin para revisión manual (sin expirar aún)
        threading.Thread(
            target=_notify_admin_expiry, args=(deal_id, titulo, None), daemon=True
        ).start()
    # Background verifica de nuevo y notifica si confirma expiración
    threading.Thread(
        target=_background_check_expiry,
        args=(deal_id, url_afiliado, titulo, precio_stored),
        daemon=True,
    ).start()
    return {"flags": new_flags, "expirado": False}


# ══════════════════════════════════════════════════════════════════════════════
# FICHA DE PRODUCTO (Haiku) — generada bajo demanda al abrir el detalle, cacheada
# para siempre en `ficha_ia`. Nunca menciona precio/descuento (ya lo muestra la UI).
# ══════════════════════════════════════════════════════════════════════════════

_FICHA_MODEL = "claude-haiku-4-5-20251001"

_FICHA_SCHEMA = {
    "type": "object",
    "properties": {
        "tipo":   {"type": "string", "enum": ["conocido", "generico"]},
        "intro":  {"type": "string"},
        "puntos": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["tipo", "intro", "puntos"],
    "additionalProperties": False,
}

_FICHA_SYSTEM_PROMPT = """Eres redactor de fichas de producto para Flipazo, un canal español de chollos.
Escribes SOLO la descripción del producto — el precio, el descuento y el ahorro ya se
muestran aparte en la web, así que NUNCA los menciones ni justifiques por qué el precio es bueno.

Para cada producto decides tú el tipo:

TIPO "conocido" — identificas con confianza la marca Y el modelo exacto (ej. "Samsung Neo QLED
QN1EH", "Sony WH-1000XM5", "iPhone 15 Pro"):
- "intro": 2-4 frases en español, estilo ficha de producto, con características reales del
  modelo que conozcas con certeza.
- "puntos": 3-5 bullets, cada uno con UN emoji + un rasgo destacado en negrita markdown
  (**así**) + explicación breve.

TIPO "generico" — NO reconoces el modelo exacto, marca poco conocida, o el título no da datos
suficientes:
- "intro": 2-3 frases MUY breves — qué es y para qué sirve, usando solo lo que dice el título.
  Nada de relleno.
- "puntos": array vacío [].

REGLA DE SEGURIDAD (aplica siempre, en ambos tipos): NUNCA afirmes un número concreto (Hz, mAh,
Wh, GB, W, pulgadas exactas, etc.) que no venga en el título o los datos que te paso. Si no
estás seguro de un dato concreto, descríbelo en términos generales ("batería de larga
duración", "pantalla grande") en vez de inventar una cifra.

Nunca menciones precio, descuento, ahorro, ni "por qué es una buena oferta".

Responde SOLO el JSON pedido."""

# Tope diario de seguridad (contador en memoria, se resetea al reiniciar el servicio).
_FICHA_CAP_DIARIO = int(os.getenv("FICHA_IA_CAP_DIARIO", "300"))
_ficha_contador: dict = {"fecha": None, "n": 0}
_ficha_lock = threading.Lock()


def _ficha_puede_generar() -> bool:
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _ficha_lock:
        if _ficha_contador["fecha"] != hoy:
            _ficha_contador["fecha"] = hoy
            _ficha_contador["n"] = 0
        if _ficha_contador["n"] >= _FICHA_CAP_DIARIO:
            return False
        _ficha_contador["n"] += 1
        return True


def _generar_ficha_ia(titulo: str, tienda: str, categoria: str) -> dict | None:
    """Llama Haiku para generar la ficha. None si falla o no está configurado."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=_FICHA_MODEL,
            max_tokens=600,
            system=_FICHA_SYSTEM_PROMPT,
            output_config={"format": {"type": "json_schema", "schema": _FICHA_SCHEMA}},
            messages=[{
                "role": "user",
                "content": json.dumps(
                    {"titulo": (titulo or "")[:150], "tienda": tienda or "", "categoria": categoria or ""},
                    ensure_ascii=False,
                ),
            }],
        )
        text = next((b.text for b in resp.content if b.type == "text"), "")
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("tipo") not in ("conocido", "generico"):
            return None
        es_conocido = data["tipo"] == "conocido"
        return {
            "tipo":   data["tipo"],
            "intro":  str(data.get("intro") or "")[:1200],
            "puntos": [str(p)[:200] for p in (data.get("puntos") or [])][:5] if es_conocido else [],
        }
    except Exception as e:
        print(f"⚠️  ficha_ia error: {e}")
        return None


@app.get("/api/deals/{deal_id}/ficha")
def get_ficha_ia(deal_id: str):
    """Ficha de producto para el detalle ampliado. Cacheada en BD tras la 1ª generación."""
    with _get_db() as con:
        row = con.execute(
            "SELECT titulo, tienda, categoria, ficha_ia FROM deals_publicados WHERE deal_id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            return JSONResponse(status_code=404, content={"error": "deal no encontrado"})

        if row["ficha_ia"]:
            try:
                return JSONResponse(content=json.loads(row["ficha_ia"]))
            except Exception:
                pass  # caché corrupta — regenerar abajo

        if not _ficha_puede_generar():
            return JSONResponse(status_code=429, content={"error": "límite diario alcanzado, inténtalo más tarde"})

        ficha = _generar_ficha_ia(row["titulo"], row["tienda"], row["categoria"])
        if not ficha:
            return JSONResponse(status_code=503, content={"error": "no disponible por ahora"})

        con.execute(
            "UPDATE deals_publicados SET ficha_ia = ?, ficha_generada_en = ? WHERE deal_id = ?",
            (json.dumps(ficha, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), deal_id),
        )
        con.commit()
        return JSONResponse(content=ficha)


@app.get("/r/{deal_id}")
def redirect_afiliado(deal_id: str, request: Request, canal: str = "web", beacon: int = 0,
                      lugar: str = "", o: str = "", s: str = ""):
    """Redirect afiliado con tracking de click. `beacon=1` → solo registra el click y
    devuelve 204 (sin redirigir): lo usa el beacon no bloqueante del frontend, que ya
    navega directo a la tienda con el <a> (y le pone él la etiqueta). IP real vía
    X-Forwarded-For (tras nginx). `lugar` = dónde estaba el enlace, `o` = de dónde
    llegó la visita, `s` = sesión (analytics/metricas.py)."""
    with _get_db() as con:
        row = con.execute(
            "SELECT url_afiliado, tienda FROM deals_publicados WHERE deal_id = ?",
            (deal_id,)
        ).fetchone()
        if not row or not row["url_afiliado"]:
            if beacon:
                return Response(status_code=204)
            return JSONResponse(status_code=404, content={"error": "deal no encontrado"})
        url = _etiquetar(row["url_afiliado"], canal, lugar, deal_id[:12])
        try:
            _met.registrar_click(con, request, deal_id=deal_id, canal=canal, tipo="oferta",
                                 tienda=row["tienda"] or "", lugar=lugar, origen=o, sesion=s,
                                 etiqueta=f"{canal}.{lugar}" if lugar else canal,
                                 admin=_require_admin(request) is not None)
            con.commit()
        except Exception as e:
            print(f"⚠️  click {deal_id}: {e}")
    if beacon:
        return Response(status_code=204)
    return RedirectResponse(url=url, status_code=302)


@app.get("/r/c/{promo_id}")
def redirect_cupon(promo_id: str, request: Request, canal: str = "web", beacon: int = 0,
                   lugar: str = "", o: str = "", s: str = ""):
    """Clic en un cupón (portada, /cupones, Telegram). Antes iban directos a la tienda
    y no se contaban: así se escaparon las dos primeras ventas de Carrefour."""
    with _get_db() as con:
        row = con.execute("SELECT url, tienda FROM promociones WHERE promo_id = ?", (promo_id,)).fetchone()
        if not row or not row["url"]:
            return Response(status_code=204) if beacon else RedirectResponse("https://www.flipazo.es/cupones", 302)
        url = _etiquetar(row["url"], canal, lugar or "cupon", f"c{promo_id}")
        try:
            _met.registrar_click(con, request, deal_id=f"cupon:{promo_id}", canal=canal, tipo="cupon",
                                 tienda=row["tienda"] or "", lugar=lugar, origen=o, sesion=s,
                                 ref=promo_id, etiqueta=f"{canal}.{lugar or 'cupon'}",
                                 admin=_require_admin(request) is not None)
            con.commit()
        except Exception as e:
            print(f"⚠️  click cupón {promo_id}: {e}")
    return Response(status_code=204) if beacon else RedirectResponse(url=url, status_code=302)


@app.get("/r/p/{slug}")
def redirect_precio(slug: str, request: Request, t: str = "", canal: str = "web", beacon: int = 0,
                    lugar: str = "precio", o: str = "", s: str = ""):
    """Clic en una tienda desde las páginas de precios vigilados (/precio/<slug>)."""
    d = (_vig_datos() or {}).get(slug)
    if not d:
        return Response(status_code=204) if beacon else RedirectResponse(f"https://www.flipazo.es/precio/{slug}", 302)
    tienda = next((x for x in list(d.get("tiendas") or []) + list(d.get("reacond") or [])
                   if x.get("tienda") == t), None) or d.get("mejor") or {}
    if not tienda.get("url"):
        return Response(status_code=204) if beacon else RedirectResponse(f"https://www.flipazo.es/precio/{slug}", 302)
    url = _etiquetar(tienda["url"], canal, lugar, slug[:40])
    try:
        with _get_db() as con:
            _met.registrar_click(con, request, deal_id=f"precio:{slug}", canal=canal, tipo="precio",
                                 tienda=tienda.get("tienda") or "", lugar=lugar, origen=o, sesion=s,
                                 ref=slug, etiqueta=f"{canal}.{lugar}",
                                 admin=_require_admin(request) is not None)
            con.commit()
    except Exception as e:
        print(f"⚠️  click precio {slug}: {e}")
    return Response(status_code=204) if beacon else RedirectResponse(url=url, status_code=302)


@app.get("/r/x/{u}")
def beacon_externo(u: str, request: Request, canal: str = "web", lugar: str = "",
                   o: str = "", s: str = ""):
    """Clic hacia cualquier otra web que no es una tienda (canal de Telegram, redes…):
    solo se anota, el navegador ya va directo. Dos segmentos (/r/x/<host>) para que
    no lo capture /r/{deal_id}."""
    host = _re.sub(r"[^a-z0-9.-]", "", (u or "").lower())[:60]
    if host:
        try:
            with _get_db() as con:
                _met.registrar_click(con, request, deal_id=f"ext:{host}", canal=canal, tipo="externo",
                                     tienda=host, lugar=lugar, origen=o, sesion=s, ref=host,
                                     admin=_require_admin(request) is not None)
                con.commit()
        except Exception:
            pass
    return Response(status_code=204)


@app.post("/api/v")
async def registrar_visita(request: Request):
    """Página vista (fz-metricas.js, con sendBeacon). Sin cookies: la sesión es un id
    aleatorio en sessionStorage. Sirve para saber por dónde entra la gente y cuántos
    de los que entran acaban pinchando una oferta."""
    try:
        d = json.loads((await request.body())[:1500] or b"{}")
        if not isinstance(d, dict):
            return Response(status_code=204)
        with _get_db() as con:
            _met.registrar_visita(con, request, d, admin=_require_admin(request) is not None)
            con.commit()
    except Exception:
        pass
    return Response(status_code=204)


# ── Enlaces de bio contables (Threads, Instagram…) ───────────────────────────
# Redirect propio que cuenta cada click en el servidor (100% fiable, sin depender
# de cookies ni Google Analytics) y redirige a flipazo.es con UTM (para que GA
# también atribuya a quienes consienten). Ver clicks en /go-stats/{slug}.
_BIO_LINKS = {
    "threads":   "https://www.flipazo.es/desde-threads?utm_source=threads&utm_medium=bio&utm_campaign=perfil",
    "instagram": "https://www.flipazo.es/?utm_source=instagram&utm_medium=bio&utm_campaign=perfil",
    "tiktok":    "https://www.flipazo.es/?utm_source=tiktok&utm_medium=bio&utm_campaign=perfil",
    "youtube":   "https://www.flipazo.es/?utm_source=youtube&utm_medium=bio&utm_campaign=perfil",
}


@app.get("/go/{slug}")
def go_bio(slug: str, request: Request):
    """Enlace de bio contable: registra el click y redirige a flipazo.es con UTM.

    Solo se REGISTRAN los slugs de `_BIO_LINKS`. Antes se registraba cualquier
    cosa, así que un escáner pidiendo `/go/aboutphp` creaba un "enlace" que salía
    en /mis-links — y con 2 peticiones desde localhost lucía un 100% de
    conversión. La redirección sí sigue funcionando para cualquier slug: quien
    llegue con un enlace viejo o mal escrito acaba en la home igualmente.
    """
    slug = "".join(c for c in (slug or "").lower() if c.isalnum() or c in "-_")[:32]
    conocido = slug in _BIO_LINKS
    destino = _BIO_LINKS.get(slug) or (
        f"https://www.flipazo.es/?utm_source={slug or 'bio'}&utm_medium=bio&utm_campaign=perfil"
    )
    # `h-<historia>`: el enlace que la cuenta deja como respuesta al final de una
    # historia de Threads (scripts/responder_hilos.py). Uno por historia para saber
    # cuál trae clics; flipazo.es/h/<historia> llega aquí por el rewrite de Vercel.
    if not conocido and _re.fullmatch(r"h-[a-z0-9-]{2,30}", slug):
        conocido = True
        destino = ("https://www.flipazo.es/desde-threads?utm_source=threads"
                   f"&utm_medium=respuesta&utm_campaign={slug[2:]}")
    if conocido:
        ip = request.headers.get("X-Forwarded-For", "")
        ip = (ip.split(",")[0].strip() if ip else (request.client.host if request.client else "unknown"))
        try:
            with _get_db() as con:
                con.execute(
                    "INSERT INTO clicks (deal_id, canal, ip, ts, user_agent) VALUES (?, ?, ?, ?, ?)",
                    ("bio:" + slug, "bio:" + slug, ip[:64],
                     datetime.now(timezone.utc).isoformat(),
                     (request.headers.get("User-Agent") or "")[:300]),
                )
                con.commit()
        except Exception:
            pass  # nunca bloquear la redirección por un fallo de logging
    elif slug:
        # Si un día se añade un enlace nuevo y se olvida darlo de alta aquí, esto
        # lo delata en el log en vez de perder los clics en silencio.
        print(f"⚠️  /go/{slug}: slug no registrado en _BIO_LINKS — clic no contabilizado")
    return RedirectResponse(url=destino, status_code=302)


# Ventana para atribuir una conversión. Antes no había ninguna: valía cualquier
# clic en un deal POSTERIOR al de la bio, aunque fuera semanas después. Las dos
# "conversiones" que mostraba el panel ocurrieron a 8,5 h y 23,4 h — eso no es
# atribución, es coincidencia.
_CONV_VENTANA_MIN = 30


def _clics_bio(con, key: str) -> tuple[list, int]:
    """Clics humanos de un enlace de bio y cuántos se descartaron por ser bots."""
    filas = con.execute(
        "SELECT ip, ts, COALESCE(user_agent,'') ua FROM clicks WHERE deal_id = ?",
        (key,)).fetchall()
    humanos = [r for r in filas if not _es_bot(r["ip"], r["ua"])]
    return humanos, len(filas) - len(humanos)


@app.get("/go-stats/{slug}")
def go_bio_stats(slug: str):
    """Clicks de un enlace de bio: total, IPs únicas y desglose por día.

    Solo cuenta personas — ver analytics/bots.py."""
    slug = "".join(c for c in (slug or "").lower() if c.isalnum() or c in "-_")[:32]
    key = "bio:" + slug
    with _get_db() as con:
        humanos, descartados = _clics_bio(con, key)
    por_dia: dict = {}
    for r in humanos:
        por_dia[r["ts"][:10]] = por_dia.get(r["ts"][:10], 0) + 1
    return {
        "slug": slug,
        "destino": _BIO_LINKS.get(slug),
        "clicks_total": len(humanos),
        "clicks_unicos_ip": len({r["ip"] for r in humanos if r["ip"]}),
        "clicks_bots_descartados": descartados,
        "por_dia": dict(sorted(por_dia.items(), reverse=True)[:60]),
    }


def _geolocalizar_ips(ips: list) -> dict:
    """País/ciudad de una lista de IPs. Cachea en la tabla ip_geo y consulta las
    nuevas en ip-api.com (batch, gratis). Devuelve {ip: {country, code, city}}."""
    import ipaddress
    out: dict = {}
    ips = [ip for ip in dict.fromkeys(ips) if ip]  # únicas, orden estable
    if not ips:
        return out
    with _get_db() as con:
        con.execute("CREATE TABLE IF NOT EXISTS ip_geo "
                    "(ip TEXT PRIMARY KEY, country TEXT, country_code TEXT, city TEXT, ts TEXT)")
        con.commit()
        ph = ",".join("?" * len(ips))
        for r in con.execute(f"SELECT ip, country, country_code, city FROM ip_geo WHERE ip IN ({ph})", ips):
            out[r["ip"]] = {"country": r["country"], "code": r["country_code"], "city": r["city"]}
    faltan = []
    for ip in ips:
        if ip in out:
            continue
        try:
            if ipaddress.ip_address(ip).is_global:
                faltan.append(ip)
        except Exception:
            pass
    nuevos = []
    for i in range(0, len(faltan), 100):
        chunk = faltan[i:i + 100]
        try:
            resp = _http.post("http://ip-api.com/batch?fields=status,country,countryCode,city,query",
                              json=chunk, timeout=8)
            for it in (resp.json() if resp.ok else []):
                if it.get("status") == "success":
                    ip = it.get("query")
                    g = {"country": it.get("country"), "code": it.get("countryCode"), "city": it.get("city")}
                    out[ip] = g
                    nuevos.append((ip, g["country"], g["code"], g["city"],
                                   datetime.now(timezone.utc).isoformat()))
        except Exception:
            break
    if nuevos:
        try:
            with _get_db() as con:
                con.executemany("INSERT OR REPLACE INTO ip_geo (ip,country,country_code,city,ts) "
                                "VALUES (?,?,?,?,?)", nuevos)
                con.commit()
        except Exception:
            pass
    return out


@app.get("/go-detail/{slug}")
def go_bio_detail(slug: str):
    """Detalle de un enlace de bio: ubicaciones (país/ciudad), heatmap día×hora
    (hora de Madrid), distribución horaria/semanal y conversión aproximada."""
    from collections import Counter
    slug = "".join(c for c in (slug or "").lower() if c.isalnum() or c in "-_")[:32]
    key = "bio:" + slug
    with _get_db() as con:
        rows, bots_descartados = _clics_bio(con, key)
        # Conversión: de las personas que llegaron por este enlace, cuántas
        # clicaron un deal DENTRO de la ventana. Se resuelve en Python porque
        # son cientos de filas y así el criterio queda legible y auditable.
        ips_humanas = {r["ip"] for r in rows if r["ip"]}
        deal_por_ip: dict = {}
        if ips_humanas:
            ph = ",".join("?" * len(ips_humanas))
            for d in con.execute(
                f"SELECT ip, ts FROM clicks WHERE deal_id NOT LIKE 'bio:%' AND deal_id NOT LIKE 'hist:%' AND ip IN ({ph})",
                tuple(ips_humanas),
            ):
                deal_por_ip.setdefault(d["ip"], []).append(d["ts"])

    def _dt(s: str):
        try:
            return datetime.fromisoformat(s)
        except Exception:
            return None

    bio_por_ip: dict = {}
    for r in rows:
        if r["ip"]:
            bio_por_ip.setdefault(r["ip"], []).append(r["ts"])
    convertidas = set()
    for ip, bio_ts in bio_por_ip.items():
        for bts in bio_ts:
            b = _dt(bts)
            if not b:
                continue
            for dts in deal_por_ip.get(ip, []):
                d = _dt(dts)
                if d and 0 <= (d - b).total_seconds() <= _CONV_VENTANA_MIN * 60:
                    convertidas.add(ip)
                    break
            if ip in convertidas:
                break
    conv = len(convertidas)

    total = len(rows)
    ips = [r["ip"] for r in rows if r["ip"]]
    geo_map = _geolocalizar_ips(ips)
    paises, ciudades = Counter(), Counter()
    for ip in ips:
        g = geo_map.get(ip)
        if g and g.get("country"):
            paises[(g["country"], g.get("code") or "")] += 1
            if g.get("city"):
                ciudades[(g["city"], g.get("code") or "")] += 1
    try:
        from zoneinfo import ZoneInfo
        TZ = ZoneInfo("Europe/Madrid")
    except Exception:
        TZ = None
    heat = [[0] * 24 for _ in range(7)]
    por_hora, por_dow = [0] * 24, [0] * 7
    for r in rows:
        try:
            dt = datetime.fromisoformat(r["ts"])
            if TZ:
                dt = dt.astimezone(TZ)
            heat[dt.weekday()][dt.hour] += 1
            por_hora[dt.hour] += 1
            por_dow[dt.weekday()] += 1
        except Exception:
            pass
    visitantes = len({ip for ip in ips})
    return {
        "slug": slug,
        "clicks_total": total,
        "clicks_unicos_ip": visitantes,
        "geo": {
            "paises":   [{"pais": k[0], "code": k[1], "clicks": v} for k, v in paises.most_common(12)],
            "ciudades": [{"ciudad": k[0], "code": k[1], "clicks": v} for k, v in ciudades.most_common(12)],
            "sin_geo":  total - sum(paises.values()),
        },
        "heatmap": heat,
        "por_hora": por_hora,
        "por_dow": por_dow,
        "bots_descartados": bots_descartados,
        "conversion": {
            "visitantes": visitantes,
            "con_clic_deal": conv,
            "tasa": round(100 * conv / visitantes) if visitantes else 0,
            "ventana_min": _CONV_VENTANA_MIN,
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

# ── Historias de Threads en la web (/historia/<slug>) ────────────────────────
# Las historias salen de la cola de Threads (scripts/hilos_programados.json, que
# es estado vivo y no está en git). Solo se exponen las YA publicadas: la cola
# lleva semanas de historias por delante y no se pueden destripar.
# Las vistas las va apuntando scripts/responder_hilos.py en el mismo JSON.
_HILOS_COLA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "hilos_programados.json")
_HIST_CACHE: dict = {"mtime": None, "data": []}
_HIST_EVENTOS = {"llegada", "principio", "final_visto", "fin", "compartir", "compartir_wa",
                 "web", "telegram", "barra", "oferta"}


def _slug_historia(titulo: str) -> str:
    """Igual que scripts/responder_hilos.py::slug_de (las URLs /h/ y /historia/ casan)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", titulo).encode("ascii", "ignore").decode().lower()
    return _re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:30].rstrip("-")


def _historias() -> list[dict]:
    try:
        m = os.path.getmtime(_HILOS_COLA)
    except OSError:
        return []
    if m != _HIST_CACHE["mtime"]:
        try:
            cola = json.load(open(_HILOS_COLA, encoding="utf-8"))
        except Exception:
            return _HIST_CACHE["data"]
        out = []
        for h in cola:
            if not h.get("publicado_en") or not h.get("post_ids"):
                continue
            out.append({
                "slug": _slug_historia(h["titulo"]), "titulo": h["titulo"],
                "fecha": h.get("fecha"), "tema": h.get("tema"),
                "posts": h.get("posts") or [],
                "vistas": h.get("vistas") or h.get("vistas_al_enlazar"),
                "permalink": h.get("permalink"),
                "final_web": bool(h.get("enlace_post")),
            })
        _HIST_CACHE.update(mtime=m, data=out)
    return _HIST_CACHE["data"]


@app.get("/api/historias")
def get_historias(limit: int = Query(default=9, ge=1, le=50), excluir: str = "",
                  orden: str = "vistas"):
    """Historias publicadas para "Otra historia": las más leídas (o las últimas)."""
    lista = [h for h in _historias() if h["slug"] != excluir and h["posts"]]
    if orden == "recientes":
        lista.sort(key=lambda h: h["fecha"] or "", reverse=True)
    else:
        lista.sort(key=lambda h: h["vistas"] or 0, reverse=True)
    return JSONResponse(content=[{
        "slug": h["slug"], "titulo": h["titulo"], "fecha": h["fecha"], "tema": h["tema"],
        "gancho": h["posts"][0], "vistas": h["vistas"],
    } for h in lista[:limit]], headers={"Cache-Control": "public, max-age=300"})


@app.get("/api/historias/{slug}")
def get_historia(slug: str):
    h = next((x for x in _historias() if x["slug"] == slug), None)
    if not h:
        return JSONResponse(status_code=404, content={"error": "historia no encontrada"})
    return JSONResponse(content=h, headers={"Cache-Control": "public, max-age=300"})


@app.post("/api/historias/evento")
async def historia_evento(request: Request):
    """Pasos del embudo de /historia/<slug> (llega por navigator.sendBeacon, text/plain).

    Se guardan en `clicks` como deal_id = "hist:<slug>:<evento>" y canal =
    "hist:<origen>", así heredan el filtro de bots y la IP real del resto de clics.
    """
    try:
        d = json.loads((await request.body())[:2000] or b"{}")
    except Exception:
        return Response(status_code=204)
    slug = str(d.get("s") or "")
    evento = str(d.get("e") or "")
    origen = str(d.get("o") or "")[:12]
    base = evento.split(":", 1)[0]
    if not _re.fullmatch(r"[a-z0-9-]{2,40}", slug) or not (base in _HIST_EVENTOS or (
            base == "siguiente" and _re.fullmatch(r"siguiente:[a-z0-9-]{2,40}", evento))):
        return Response(status_code=204)
    if not _re.fullmatch(r"[a-z]{0,12}", origen):
        origen = "otro"
    ip = request.headers.get("X-Forwarded-For", "")
    ip = (ip.split(",")[0].strip() if ip else (request.client.host if request.client else "unknown"))
    try:
        with _get_db() as con:
            con.execute(
                "INSERT INTO clicks (deal_id, canal, ip, ts, user_agent) VALUES (?, ?, ?, ?, ?)",
                (f"hist:{slug}:{evento}", f"hist:{origen or 'directo'}", ip[:64],
                 datetime.now(timezone.utc).isoformat(),
                 (request.headers.get("User-Agent") or "")[:300]))
            con.commit()
    except Exception:
        pass
    return Response(status_code=204)


@app.post("/admin/login")
def admin_login(body: AdminLoginBody):
    """Autentica al administrador. Setea httpOnly cookie con JWT admin."""
    if not ADMIN_PASSWORD:
        return JSONResponse(
            status_code=503,
            content={"error": "Admin no configurado — añade ADMIN_PASSWORD a .env"}
        )
    ok_user = _hmac.compare_digest(body.username.encode(), ADMIN_USERNAME.encode())
    ok_pass = _hmac.compare_digest(body.password.encode(), ADMIN_PASSWORD.encode())
    if not (ok_user and ok_pass):
        return JSONResponse(status_code=401, content={"error": "Credenciales incorrectas"})
    token = _jwt_create({"role": "admin", "sub": body.username}, JWT_ADMIN_HOURS)
    response = JSONResponse({"ok": True, "expires_in": JWT_ADMIN_HOURS * 3600})
    _set_admin_cookie(response, token)
    return response


def _anotar_ip_admin(request: Request) -> None:
    """La IP desde la que se usa el panel es nuestra: sus clics son pruebas."""
    try:
        with _get_db() as con:
            _met.marcar_ip_test(con, _met.ip_de(request))
            con.commit()
    except Exception:
        pass


@app.get("/admin/me")
def admin_me(request: Request):
    """Verifica si hay sesión admin activa. Usado por el panel para comprobar auth."""
    payload = _require_admin(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    _anotar_ip_admin(request)
    return {"username": payload.get("sub", "")}


_METRICAS_CACHE: dict = {}


@app.get("/admin/metricas")
def admin_metricas(request: Request, dias: int = Query(default=30, ge=1, le=365)):
    """Panel de métricas de /elmeromero: clics de personas, bots y pruebas nuestras,
    visitas, por dónde entra la gente, qué sitio de la web vende (analytics/metricas.py)."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    _anotar_ip_admin(request)
    c = _METRICAS_CACHE.get(dias)
    if c and time.time() - c[0] < 60:
        return JSONResponse(content=c[1])
    with _get_db() as con:
        datos = _met.resumen(con, dias)
    _METRICAS_CACHE[dias] = (time.time(), datos)
    return JSONResponse(content=datos)


@app.post("/admin/logout")
def admin_logout():
    """Cierra sesión admin eliminando la cookie httpOnly."""
    response = JSONResponse({"ok": True})
    _clear_admin_cookie(response)
    return response


@app.get("/admin/deals")
def admin_deals(
    request:   Request,
    limit:     int = Query(default=50, ge=1, le=200),
    offset:    int = Query(default=0,  ge=0),
    tipo:      Optional[str] = Query(default=None),
    tienda:    Optional[str] = Query(default=None),
    busqueda:  Optional[str] = Query(default=None),
    expirado:  Optional[int] = Query(default=None),
):
    """Lista deals con métricas de clicks y votos. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})

    where, params = [], []
    if tipo:
        where.append("d.tipo = ?"); params.append(tipo.upper())
    if tienda:
        where.append("d.tienda = ?"); params.append(tienda)
    if busqueda:
        where.append("d.titulo LIKE ?"); params.append(f"%{busqueda}%")
    if expirado is not None:
        where.append("COALESCE(d.expirado, 0) = ?"); params.append(expirado)

    where_sql = "WHERE " + " AND ".join(where) if where else ""

    sql = f"""
        SELECT
            d.rowid, d.deal_id, d.titulo, d.tienda, d.tipo,
            d.precio          AS precio_actual,
            d.precio_original, d.descuento_pct,
            d.imagen_url,      d.publicado_en,
            d.url_afiliado,
            COALESCE(d.votes_up,      0) AS votes_up,
            COALESCE(d.votes_down,    0) AS votes_down,
            COALESCE(d.categoria,    '') AS categoria,
            COALESCE(d.flags_expirado,0) AS flags_expirado,
            COALESCE(d.expirado,      0) AS expirado,
            COUNT(c.id)                                          AS clicks_total,
            SUM(CASE WHEN c.canal = 'telegram' THEN 1 ELSE 0 END) AS clicks_telegram,
            SUM(CASE WHEN c.canal = 'web'      THEN 1 ELSE 0 END) AS clicks_web
        FROM deals_publicados d
        LEFT JOIN clicks c ON d.deal_id = c.deal_id
        {where_sql}
        GROUP BY d.deal_id
        ORDER BY d.publicado_en DESC
        LIMIT ? OFFSET ?
    """
    params_count = list(params)
    params += [limit, offset]

    with _get_db() as con:
        rows  = con.execute(sql, params).fetchall()
        total = con.execute(
            f"SELECT COUNT(*) FROM deals_publicados d {where_sql}", params_count
        ).fetchone()[0]

    deals = []
    for r in rows:
        d = dict(r)
        d["precio_actual"]   = d["precio_actual"]   or 0.0
        d["precio_original"] = d["precio_original"] or 0.0
        d["descuento_pct"]   = d["descuento_pct"]   or 0
        d["imagen_url"]      = d["imagen_url"]       or ""
        d["clicks_total"]    = d["clicks_total"]     or 0
        d["clicks_telegram"] = d["clicks_telegram"]  or 0
        d["clicks_web"]      = d["clicks_web"]       or 0
        deals.append(d)

    return {"deals": deals, "total": total, "limit": limit, "offset": offset}


@app.delete("/admin/deals/bulk")
def admin_bulk_delete_deals(body: BulkDeleteDealsBody, request: Request):
    """Elimina múltiples deals en una sola operación. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    if not body.deal_ids:
        return {"deleted": 0}
    placeholders = ",".join("?" * len(body.deal_ids))
    now = datetime.utcnow().isoformat()
    with _get_db() as con:
        rows = con.execute(
            f"SELECT deal_id, titulo, tienda, precio FROM deals_publicados WHERE deal_id IN ({placeholders})",
            body.deal_ids,
        ).fetchall()
        for row in rows:
            con.execute(
                "INSERT OR IGNORE INTO deals_borrados (deal_id, titulo, tienda, precio, borrado_en) VALUES (?,?,?,?,?)",
                (*row, now),
            )
        deleted = con.execute(
            f"DELETE FROM deals_publicados WHERE deal_id IN ({placeholders})",
            body.deal_ids,
        ).rowcount
        con.commit()
    return {"deleted": deleted}


@app.delete("/admin/deals/{deal_id}")
def admin_delete_deal(deal_id: str, request: Request):
    """Elimina un deal permanentemente. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    now = datetime.utcnow().isoformat()
    with _get_db() as con:
        row = con.execute(
            "SELECT deal_id, titulo, tienda, precio FROM deals_publicados WHERE deal_id = ?", (deal_id,)
        ).fetchone()
        if row is None:
            return JSONResponse(status_code=404, content={"error": "Deal no encontrado"})
        con.execute(
            "INSERT OR IGNORE INTO deals_borrados (deal_id, titulo, tienda, precio, borrado_en) VALUES (?,?,?,?,?)",
            (*row, now),
        )
        con.execute("DELETE FROM deals_publicados WHERE deal_id = ?", (deal_id,))
        con.commit()
    return {"deleted": True, "deal_id": deal_id}


@app.patch("/admin/deals/{deal_id}")
def admin_patch_deal(deal_id: str, body: PatchDealBody, request: Request):
    """Edita título y/o url_afiliado de un deal. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    updates = {}
    if body.titulo is not None:
        updates["titulo"] = body.titulo.strip()
    if body.url_afiliado is not None:
        updates["url_afiliado"] = body.url_afiliado.strip()
    if body.expirado is not None:
        updates["expirado"] = int(body.expirado)
    if not updates:
        return JSONResponse(status_code=400, content={"error": "Nada que actualizar"})
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [deal_id]
    with _get_db() as con:
        updated = con.execute(
            f"UPDATE deals_publicados SET {set_clause} WHERE deal_id = ?", values
        ).rowcount
        con.commit()
    if updated == 0:
        return JSONResponse(status_code=404, content={"error": "Deal no encontrado"})
    return {"updated": True, "deal_id": deal_id, **updates}


# ══════════════════════════════════════════════════════════════════════════════
# PRECIOS — panel de admin
#
# Los 22,6 M de precios que guardamos no se veían por ningún sitio: el endpoint
# /api/price-history existía y no lo llamaba nadie. Esto los hace mirables.
#
# Solo se puede buscar por NOMBRE lo que tiene nombre guardado: Decathlon y
# ToysRus (tablas propias, ~175 k productos) y los deals publicados con hist_pid.
# En price_history nunca guardamos el título, así que sus 1,5 M de productos solo
# son accesibles por id. Es una limitación real, no una decisión de diseño.
# ══════════════════════════════════════════════════════════════════════════════

_FUENTES_PRECIO = {
    # fuente → (tabla_productos, col_id, col_nombre, tabla_precios, tienda_fija)
    "decathlon": ("decathlon_productos", "model_id", "nombre", "decathlon_precios", "Decathlon"),
    "toysrus":   ("toysrus_productos",   "ean",     "nombre", "toysrus_precios",   "ToysRus"),
}


@app.get("/admin/precios/buscar")
def admin_precios_buscar(request: Request, q: str = Query(default="", max_length=80)):
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    q = (q or "").strip()
    if len(q) < 2:
        return JSONResponse(content=[])
    like = f"%{q}%"
    out = []
    with _get_db() as con:
        for fuente, (tprod, cid, cnom, tprec, tienda) in _FUENTES_PRECIO.items():
            try:
                filas = con.execute(f"""
                    SELECT p.{cid} AS id, p.{cnom} AS titulo,
                           (SELECT precio FROM {tprec} x WHERE x.{cid} = p.{cid}
                             ORDER BY x.fecha DESC LIMIT 1) AS precio,
                           (SELECT COUNT(DISTINCT fecha) FROM {tprec} x WHERE x.{cid} = p.{cid}) AS dias
                    FROM {tprod} p WHERE p.{cnom} LIKE ? LIMIT 25
                """, (like,)).fetchall()
            except Exception:
                continue
            for f in filas:
                if f["precio"] is None:
                    continue
                out.append({"fuente": fuente, "id": str(f["id"]), "titulo": f["titulo"],
                            "tienda": tienda, "precio": f["precio"], "dias": f["dias"] or 0})
        # Deals publicados que dejaron rastro al histórico general
        filas = con.execute("""
            SELECT hist_pid AS id, titulo, tienda, precio,
                   (SELECT COUNT(DISTINCT fecha) FROM price_history x
                     WHERE x.asin = d.hist_pid AND x.tienda = d.tienda) AS dias
            FROM deals_publicados d
            WHERE COALESCE(hist_pid,'') != '' AND titulo LIKE ? LIMIT 25
        """, (like,)).fetchall()
        for f in filas:
            out.append({"fuente": "historico", "id": str(f["id"]), "titulo": f["titulo"],
                        "tienda": f["tienda"], "precio": f["precio"], "dias": f["dias"] or 0})
    out.sort(key=lambda x: -x["dias"])
    return JSONResponse(content=out[:40])


@app.get("/admin/precios/serie")
def admin_precios_serie(request: Request, fuente: str = Query(default="historico"),
                        id: str = Query(default=""), tienda: str = Query(default=""),
                        dias: int = Query(default=90, ge=7, le=400)):
    """Serie + la referencia que calcula el pipeline + los días que publicamos."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    if not id:
        return JSONResponse(status_code=400, content={"error": "falta id"})
    desde = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%d")

    with _get_db() as con:
        if fuente in _FUENTES_PRECIO:
            _, cid, cnom, tprec, tienda_fija = _FUENTES_PRECIO[fuente]
            tprod = _FUENTES_PRECIO[fuente][0]
            puntos = con.execute(
                f"SELECT fecha, precio FROM {tprec} WHERE {cid} = ? AND fecha >= ? ORDER BY fecha",
                (id, desde)).fetchall()
            row = con.execute(f"SELECT {cnom} AS titulo FROM {tprod} WHERE {cid} = ?", (id,)).fetchone()
            titulo, tienda = (row["titulo"] if row else id), tienda_fija
        else:
            puntos = con.execute(
                "SELECT fecha, precio FROM price_history WHERE asin = ? AND tienda = ? "
                "AND fecha >= ? ORDER BY fecha", (id, tienda, desde)).fetchall()
            row = con.execute("SELECT titulo FROM deals_publicados WHERE hist_pid = ? AND tienda = ? "
                              "ORDER BY publicado_en DESC LIMIT 1", (id, tienda)).fetchone()
            titulo = row["titulo"] if row else id

        # Días en que publicamos este producto: la marca que dice si acertamos
        pubs = con.execute("""
            SELECT substr(publicado_en,1,10) AS fecha, precio, precio_original, descuento_pct
            FROM deals_publicados
            WHERE tienda = ? AND (COALESCE(hist_pid,'') = ? OR ? = '')
              AND substr(publicado_en,1,10) >= ?
            ORDER BY publicado_en
        """, (tienda, id, "" if fuente in _FUENTES_PRECIO else id, desde)).fetchall() \
            if fuente == "historico" else []

    serie = [{"fecha": p["fecha"], "precio": p["precio"]} for p in puntos]
    ref = referencia_de_serie([(p["fecha"], p["precio"]) for p in puntos])
    return JSONResponse(content={
        "titulo": titulo, "tienda": tienda, "fuente": fuente, "id": id,
        "puntos": serie,
        "referencia": ref[0] if ref else None,
        "dias_datos": ref[1] if ref else len({p["fecha"] for p in puntos}),
        "publicaciones": [dict(p) for p in pubs],
    })


@app.get("/admin/precios/salud")
def admin_precios_salud(request: Request):
    """Por tienda: cuánto seguimos, desde cuándo, y si sus precios se mueven.

    Lee de `precios_resumen`, que calcula el cron de las 6:45. Calcularlo aquí
    tardaba 130 s sobre los 22,6 M de filas y el panel moría por timeout."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with _get_db() as con:
            filas = con.execute(
                "SELECT * FROM precios_resumen ORDER BY obs DESC").fetchall()
    except Exception:
        return JSONResponse(content=[])          # aún no se ha calculado nunca
    return JSONResponse(content=[{
        "tienda": r["tienda"], "obs": r["obs"], "productos": r["productos"],
        "dias": r["dias"], "ultima": r["ultima"],
        "al_dia": r["ultima"] == hoy,
        "con_movimiento": r["con_movimiento"],
        "calculado_en": r["calculado_en"],
    } for r in filas])


@app.get("/admin/precios/cobertura")
def admin_precios_cobertura(request: Request):
    """Cuántos productos tienen ya histórico suficiente para generar un deal."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    try:
        with _get_db() as con:
            filas = con.execute(
                "SELECT tienda, total_30d, listos, calculado_en FROM precios_resumen "
                "ORDER BY total_30d DESC").fetchall()
    except Exception:
        return JSONResponse(content=[])
    return JSONResponse(content=[{
        "tienda": r["tienda"], "total": r["total_30d"] or 0, "listos": r["listos"] or 0,
        "pct": round((r["listos"] or 0) * 100 / r["total_30d"]) if r["total_30d"] else 0,
        "calculado_en": r["calculado_en"],
    } for r in filas])


@app.get("/admin/stats")
def admin_stats(request: Request):
    """Estadísticas globales: totales, clicks, top deals. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})

    with _get_db() as con:
        total_deals   = con.execute("SELECT COUNT(*) FROM deals_publicados").fetchone()[0]
        # En catálogo = lo que la web puede mostrar (ventana de 30 días). Sin este
        # dato, admin y web daban cifras distintas sin explicación aparente.
        deals_catalogo = con.execute(
            "SELECT COUNT(*) FROM deals_publicados WHERE publicado_en >= datetime('now','-30 days')"
        ).fetchone()[0]
        today_deals   = con.execute(
            "SELECT COUNT(*) FROM deals_publicados WHERE publicado_en >= date('now')"
        ).fetchone()[0]
        total_clicks  = con.execute("SELECT COUNT(*) FROM clicks WHERE deal_id NOT LIKE 'hist:%'").fetchone()[0]
        today_clicks  = con.execute(
            "SELECT COUNT(*) FROM clicks WHERE ts >= date('now') AND deal_id NOT LIKE 'hist:%'"
        ).fetchone()[0]
        total_users   = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        premium_users = con.execute("SELECT COUNT(*) FROM users WHERE premium = 1").fetchone()[0]

        top_deals = con.execute("""
            SELECT d.deal_id, d.titulo, d.tienda, d.tipo,
                   COALESCE(d.votes_up,   0) AS votes_up,
                   COALESCE(d.votes_down, 0) AS votes_down,
                   COUNT(c.id) AS clicks
            FROM deals_publicados d
            LEFT JOIN clicks c ON d.deal_id = c.deal_id
            GROUP BY d.deal_id
            ORDER BY clicks DESC
            LIMIT 10
        """).fetchall()

        clicks_canal  = con.execute(
            "SELECT canal, COUNT(*) FROM clicks WHERE deal_id NOT LIKE 'hist:%' GROUP BY canal ORDER BY 2 DESC"
        ).fetchall()

        deals_tienda = con.execute(
            "SELECT tienda, COUNT(*) FROM deals_publicados GROUP BY tienda ORDER BY 2 DESC"
        ).fetchall()

    return {
        "total_deals":    total_deals,
        "deals_catalogo": deals_catalogo,   # los que la web puede mostrar (30 días)
        "today_deals":    today_deals,
        "total_clicks":  total_clicks,
        "today_clicks":  today_clicks,
        "total_users":   total_users,
        "premium_users": premium_users,
        "top_deals":     [dict(r) for r in top_deals],
        "clicks_canal":  {r[0]: r[1] for r in clicks_canal},
        "deals_tienda":  {r[0]: r[1] for r in deals_tienda},
    }


# ══════════════════════════════════════════════════════════════════════════════
# AUTH / OAUTH
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/auth/google")
def auth_google():
    """Inicia el flujo OAuth con Google → redirige al usuario a Google."""
    if not GOOGLE_CLIENT_ID:
        return JSONResponse(status_code=503, content={"error": "Google OAuth no configurado"})
    state = _gen_state()
    qs = urllib.parse.urlencode({
        "client_id":     GOOGLE_CLIENT_ID,
        "redirect_uri":  GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope":         "openid email profile",
        "state":         state,
        "access_type":   "online",
        "prompt":        "select_account",
    })
    return RedirectResponse(
        f"https://accounts.google.com/o/oauth2/v2/auth?{qs}", status_code=302
    )


@app.get("/auth/google/callback")
def auth_google_callback(code: str = "", state: str = "", error: str = ""):
    """Callback de Google. Intercambia código por perfil, crea usuario, redirige con JWT."""
    if error:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=google_denied", status_code=302)
    if not _verify_state(state):
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=state_invalido", status_code=302)

    # Intercambiar código → access_token
    try:
        tr = _http.post("https://oauth2.googleapis.com/token", data={
            "code":          code,
            "client_id":     GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri":  GOOGLE_REDIRECT_URI,
            "grant_type":    "authorization_code",
        }, timeout=10)
        access_token = tr.json().get("access_token", "")
    except Exception:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=token_exchange", status_code=302)

    if not access_token:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=no_token", status_code=302)

    # Obtener perfil del usuario
    try:
        ur = _http.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        ui = ur.json()
    except Exception:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=userinfo", status_code=302)

    user_id = f"google:{ui.get('id', '')}"
    _upsert_user(user_id, ui.get("email", ""), ui.get("name", ""), ui.get("picture", ""), "google")

    token = _jwt_create({
        "role":     "user",
        "sub":      user_id,
        "email":    ui.get("email",   ""),
        "name":     ui.get("name",    ""),
        "avatar":   ui.get("picture", ""),
        "provider": "google",
    }, JWT_USER_HOURS)

    # Token en la URL para que el frontend (localStorage) lo recoja + cookie httpOnly para API calls.
    sep = "&" if "?" in FRONTEND_CUENTA else "?"
    response = RedirectResponse(f"{FRONTEND_CUENTA}{sep}token={token}", status_code=302)
    _set_user_cookie(response, token)
    return response


@app.get("/auth/apple")
def auth_apple():
    """Inicia el flujo OAuth con Apple → redirige al usuario a Apple."""
    if not APPLE_CLIENT_ID:
        return JSONResponse(status_code=503, content={"error": "Apple OAuth no configurado"})
    state = _gen_state()
    qs = urllib.parse.urlencode({
        "client_id":     APPLE_CLIENT_ID,
        "redirect_uri":  APPLE_REDIRECT_URI,
        "response_type": "code id_token",
        "response_mode": "form_post",
        "scope":         "name email",
        "state":         state,
    })
    return RedirectResponse(
        f"https://appleid.apple.com/auth/authorize?{qs}", status_code=302
    )


@app.post("/auth/apple/callback")
async def auth_apple_callback(request: Request):
    """Callback de Apple Sign In (form_post). Crea usuario y redirige con JWT."""
    try:
        form  = await request.form()
        id_tk = form.get("id_token", "")
        user_json = form.get("user", "")   # solo en el primer inicio de sesión
        error = form.get("error", "")
    except Exception:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=apple_form", status_code=302)

    if error:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=apple_denied", status_code=302)
    if not id_tk:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=apple_no_token", status_code=302)

    # Decodificar payload del id_token de Apple (sin verificar firma — suficiente para MVP)
    try:
        p = id_tk.split('.')[1]
        p += '=' * (-len(p) % 4)
        apple_info = json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=apple_decode", status_code=302)

    sub   = apple_info.get("sub", "")
    email = apple_info.get("email", "")

    name = ""
    if user_json:
        try:
            ud = json.loads(user_json).get("name", {})
            name = f"{ud.get('firstName', '')} {ud.get('lastName', '')}".strip()
        except Exception:
            pass

    user_id = f"apple:{sub}"
    _upsert_user(user_id, email, name or email, "", "apple")

    token = _jwt_create({
        "role":     "user",
        "sub":      user_id,
        "email":    email,
        "name":     name or email,
        "avatar":   "",
        "provider": "apple",
    }, JWT_USER_HOURS)

    sep = "&" if "?" in FRONTEND_CUENTA else "?"
    response = RedirectResponse(f"{FRONTEND_CUENTA}{sep}token={token}", status_code=302)
    _set_user_cookie(response, token)
    return response


@app.get("/auth/me")
def auth_me(request: Request):
    """Devuelve el perfil del usuario autenticado. Requiere JWT de usuario."""
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})

    with _get_db() as con:
        row = con.execute(
            "SELECT email, name, avatar_url, premium, newsletter, created_at FROM users WHERE id = ?",
            (payload["sub"],)
        ).fetchone()

    if not row:
        return JSONResponse(status_code=404, content={"error": "Usuario no encontrado"})

    return {
        "id":         payload["sub"],
        "email":      row["email"],
        "name":       row["name"],
        "avatar_url": row["avatar_url"],
        "premium":    bool(row["premium"]),
        "newsletter": bool(row["newsletter"]),
        "provider":   payload.get("provider", ""),
        "created_at": row["created_at"],
    }


# ══════════════════════════════════════════════════════════════════════════════
# AUTH EMAIL
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/auth/register")
def auth_register(body: RegisterBody):
    """Registro con email y contraseña. Envía email de verificación."""
    email = body.email.lower().strip()
    if not email or not body.password:
        return JSONResponse(status_code=400, content={"error": "Email y contraseña requeridos"})
    if len(body.password) < 8:
        return JSONResponse(status_code=400, content={"error": "La contraseña debe tener al menos 8 caracteres"})

    user_id = f"email:{email}"
    token   = secrets.token_urlsafe(32)
    now     = datetime.now(timezone.utc).isoformat()

    with _get_db() as con:
        existing = con.execute("SELECT id, email_verified FROM users WHERE id = ?", (user_id,)).fetchone()
        if existing:
            if existing["email_verified"]:
                return JSONResponse(status_code=409, content={"error": "Este email ya tiene cuenta. Inicia sesión."})
            # Reenviar verificación
            con.execute("UPDATE users SET verification_token = ? WHERE id = ?", (token, user_id))
        else:
            name = body.name.strip() or email.split("@")[0]
            con.execute("""
                INSERT INTO users
                  (id, email, name, avatar_url, provider, premium, password_hash,
                   email_verified, verification_token, newsletter, created_at, last_login)
                VALUES (?, ?, ?, '', 'email', 0, ?, 0, ?, 0, ?, ?)
            """, (user_id, email, name, _hash_password(body.password), token, now, now))
        con.commit()

    verify_url = f"{API_URL}/auth/verify-email?token={token}"
    html = f"""
    <div style="font-family:monospace;max-width:480px;margin:0 auto;padding:40px 24px">
      <p style="font-family:Georgia,serif;font-size:32px;font-weight:900;margin:0 0 4px">FLIPAZO</p>
      <p style="color:#888;font-size:11px;letter-spacing:.12em;text-transform:uppercase;margin:0 0 32px">El canal de ofertas más flipante de España</p>
      <p style="font-size:14px;color:#222;margin-bottom:24px">Haz clic para verificar tu dirección de email y activar tu cuenta:</p>
      <a href="{verify_url}"
         style="display:inline-block;background:#c0392b;color:#fff;padding:14px 32px;
                text-decoration:none;font-weight:700;font-size:12px;letter-spacing:.1em;text-transform:uppercase">
        VERIFICAR EMAIL →
      </a>
      <p style="color:#bbb;font-size:11px;margin-top:32px">Si no has creado esta cuenta, ignora este mensaje.</p>
    </div>
    """
    _send_email(email, "Verifica tu cuenta de Flipazo", html)
    return {"status": "verification_sent", "email": email}


@app.post("/auth/login/email")
def auth_login_email(body: EmailLoginBody):
    """Login con email y contraseña."""
    email   = body.email.lower().strip()
    user_id = f"email:{email}"

    with _get_db() as con:
        user = con.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    if not user or not _verify_password(body.password, user["password_hash"] or ""):
        return JSONResponse(status_code=401, content={"error": "Email o contraseña incorrectos"})

    if not user["email_verified"]:
        return JSONResponse(status_code=403, content={"error": "email_not_verified", "email": email})

    with _get_db() as con:
        con.execute("UPDATE users SET last_login = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), user_id))
        con.commit()

    token = _jwt_create({
        "role": "user", "sub": user_id, "email": user["email"],
        "name": user["name"], "avatar": "", "provider": "email",
    }, JWT_USER_HOURS)
    response = JSONResponse({"ok": True, "name": user["name"], "email": user["email"]})
    _set_user_cookie(response, token)
    return response


@app.post("/auth/logout")
def auth_logout():
    """Cierra sesión de usuario eliminando la cookie httpOnly."""
    response = JSONResponse({"ok": True})
    _clear_user_cookie(response)
    return response


# ── Threads OAuth — setup one-time ─────────────────────────────────────────────

@app.get("/auth/threads/start")
def threads_auth_start():
    """Redirige a Threads OAuth. Abre esta URL logueado como la cuenta de Flipazo en Threads."""
    if not THREADS_APP_SECRET:
        return JSONResponse(status_code=503, content={"error": "THREADS_APP_SECRET no configurado en .env"})
    url = (
        "https://threads.net/oauth/authorize"
        f"?client_id={THREADS_APP_ID}"
        f"&redirect_uri={urllib.parse.quote(THREADS_REDIRECT, safe='')}"
        "&scope=threads_basic,threads_content_publish,threads_delete"
        "&response_type=code"
    )
    return RedirectResponse(url, status_code=302)

@app.get("/auth/threads/callback")
def threads_auth_callback(code: str = "", error: str = ""):
    """Callback OAuth de Threads: intercambia code → short-lived → long-lived token y muestra las credenciales."""
    if error:
        return JSONResponse(status_code=400, content={"error": error})
    if not code:
        return JSONResponse(status_code=400, content={"error": "Sin code en la respuesta"})
    if not THREADS_APP_SECRET:
        return JSONResponse(status_code=503, content={"error": "THREADS_APP_SECRET no configurado"})

    # 1. Intercambiar code → short-lived token
    try:
        r1 = _http.post(
            "https://graph.threads.net/oauth/access_token",
            data={
                "client_id":     THREADS_APP_ID,
                "client_secret": THREADS_APP_SECRET,
                "code":          code,
                "grant_type":    "authorization_code",
                "redirect_uri":  THREADS_REDIRECT,
            },
            timeout=15,
        )
        d1 = r1.json()
        short_token = d1.get("access_token", "")
        if not short_token:
            return JSONResponse(status_code=502, content={"error": "No se obtuvo short-lived token", "detalle": d1})
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": f"Error intercambiando code: {e}"})

    # 2. Short-lived → long-lived (60 días)
    try:
        r2 = _http.get(
            "https://graph.threads.net/v1.0/access_token",
            params={
                "grant_type":    "th_exchange_token",
                "client_id":     THREADS_APP_ID,
                "client_secret": THREADS_APP_SECRET,
                "access_token":  short_token,
            },
            timeout=15,
        )
        d2 = r2.json()
        long_token = d2.get("access_token", "")
        expires_in = d2.get("expires_in", "?")
        if not long_token:
            return JSONResponse(status_code=502, content={"error": "No se obtuvo long-lived token", "detalle": d2})
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": f"Error intercambiando long-lived: {e}"})

    # 3. Obtener el User ID
    try:
        r3 = _http.get(
            "https://graph.threads.net/v1.0/me",
            params={"fields": "id,username", "access_token": long_token},
            timeout=15,
        )
        d3 = r3.json()
        user_id  = d3.get("id", "")
        username = d3.get("username", "")
    except Exception as e:
        user_id = username = f"(error: {e})"

    dias = round(int(expires_in) / 86400) if str(expires_in).isdigit() else expires_in
    html = f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>Threads Auth OK — Flipazo</title>
<style>
  body{{font-family:monospace;max-width:700px;margin:60px auto;padding:0 24px;background:#f8f8f8}}
  h1{{color:#1a1a1a;font-size:22px}}
  .box{{background:#fff;border:2px solid #1a1a1a;border-radius:12px;padding:24px;margin:20px 0}}
  .label{{font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:#888;margin-bottom:4px}}
  .val{{font-size:14px;word-break:break-all;background:#f0f0f0;padding:10px 14px;border-radius:8px;margin-bottom:16px}}
  .cmd{{background:#111;color:#0f0;padding:16px;border-radius:8px;font-size:12px;white-space:pre-wrap;line-height:1.7}}
  .ok{{color:#00a550;font-size:18px;font-weight:700}}
</style></head><body>
<h1>✅ Threads conectado</h1>
<p class="ok">@{username} — token válido {dias} días</p>
<div class="box">
  <div class="label">THREADS_USER_ID</div>
  <div class="val">{user_id}</div>
  <div class="label">THREADS_TOKEN (long-lived, {dias} días)</div>
  <div class="val">{long_token}</div>
</div>
<div class="box">
  <div class="label">Ejecuta esto en el servidor para activar Threads:</div>
  <div class="cmd">ssh root@204.168.199.253 "echo 'THREADS_USER_ID={user_id}' >> /home/flipazo/app/.env && echo 'THREADS_TOKEN={long_token}' >> /home/flipazo/app/.env && systemctl restart flipazo.service && echo LISTO"</div>
</div>
<p style="color:#888;font-size:12px">⚠️ Guarda el token en un lugar seguro. Este endpoint no lo almacena.</p>
</body></html>"""
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html)


@app.api_route("/auth/threads/deauthorize", methods=["GET", "POST"])
def threads_deauthorize():
    """Callback de desautorización que Meta exige para guardar la config de Threads.
    No almacenamos datos de usuarios de Threads, así que solo acusamos recibo (200)."""
    return JSONResponse(content={"ok": True})


@app.api_route("/auth/threads/delete", methods=["GET", "POST"])
def threads_data_deletion():
    """Callback de solicitud de borrado de datos (obligatorio para la config de Threads).
    Responde en el formato que Meta exige (url de estado + código). No guardamos datos
    personales de Threads, así que no hay nada que borrar."""
    code = secrets.token_hex(8)
    return JSONResponse(content={
        "url": f"https://api.flipazo.es/auth/threads/deletion-status?code={code}",
        "confirmation_code": code,
    })


@app.get("/auth/threads/deletion-status")
def threads_deletion_status(code: str = ""):
    """Estado de una solicitud de borrado. Sin datos personales almacenados → completada."""
    return JSONResponse(content={"code": code, "status": "completed"})


_threads_audience_cache: dict = {"data": None, "ts": 0.0}


@app.get("/threads-audience")
def threads_audience():
    """Demografía de seguidores de Threads (@flipazo.es): total + país/ciudad/edad/género.
    Cachea 1h en memoria — la API de Meta tarda varios segundos en resolver los 4 breakdowns."""
    now = time.time()
    if _threads_audience_cache["data"] and now - _threads_audience_cache["ts"] < 3600:
        return _threads_audience_cache["data"]
    if not THREADS_TOKEN or not THREADS_USER_ID_ENV:
        return JSONResponse(status_code=503, content={"error": "Threads no configurado"})

    base = f"https://graph.threads.net/v1.0/{THREADS_USER_ID_ENV}"
    result: dict = {"followers_count": 0, "country": [], "city": [], "age": [], "gender": []}

    try:
        r = _http.get(f"{base}/threads_insights",
                      params={"metric": "followers_count", "access_token": THREADS_TOKEN}, timeout=15)
        result["followers_count"] = r.json()["data"][0]["total_value"]["value"]
    except Exception:
        pass

    for bd in ("country", "city", "age", "gender"):
        try:
            r = _http.get(f"{base}/threads_insights",
                          params={"metric": "follower_demographics", "breakdown": bd,
                                  "access_token": THREADS_TOKEN}, timeout=20)
            tv = r.json()["data"][0].get("total_value", {})
            filas = tv.get("breakdowns", [{}])[0].get("results", [])
            result[bd] = sorted(
                [{"value": f["dimension_values"][0], "count": f.get("value", 0)} for f in filas],
                key=lambda x: -x["count"],
            )
        except Exception:
            pass

    _threads_audience_cache["data"] = result
    _threads_audience_cache["ts"] = now
    return result


@app.get("/auth/verify-email")
def auth_verify_email(token: str = ""):
    """Verifica el email con el token. Redirige a /cuenta con JWT."""
    if not token:
        return RedirectResponse(f"{FRONTEND_CUENTA}?error=token_invalido", status_code=302)

    with _get_db() as con:
        user = con.execute("SELECT * FROM users WHERE verification_token = ?", (token,)).fetchone()
        if not user:
            return RedirectResponse(f"{FRONTEND_CUENTA}?error=token_invalido", status_code=302)
        con.execute("UPDATE users SET email_verified = 1, verification_token = '' WHERE id = ?", (user["id"],))
        con.commit()

    jwt = _jwt_create({
        "role": "user", "sub": user["id"], "email": user["email"],
        "name": user["name"], "avatar": "", "provider": "email",
    }, JWT_USER_HOURS)
    response = RedirectResponse(FRONTEND_CUENTA, status_code=302)
    _set_user_cookie(response, jwt)
    return response


# ══════════════════════════════════════════════════════════════════════════════
# FAVORITOS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/user/favorites")
def get_favorites(request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})

    with _get_db() as con:
        rows = con.execute("""
            SELECT d.rowid, d.deal_id AS id, d.titulo, d.tienda, d.tipo,
                   d.precio AS precio_actual, d.precio_original, d.descuento_pct,
                   d.imagen_url, d.url_afiliado AS url_affiliate,
                   d.precio_wallapop, d.beneficio_neto, d.publicado_en AS timestamp,
                   COALESCE(d.expirado, 0) AS expirado,
                   f.created_at AS saved_at
            FROM favorites f
            JOIN deals_publicados d ON f.deal_id = d.deal_id
            WHERE f.user_id = ?
            ORDER BY f.created_at DESC
        """, (payload["sub"],)).fetchall()

    return JSONResponse(content=[dict(r) for r in rows])


@app.post("/api/user/favorites/{deal_id}")
def add_favorite(deal_id: str, request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})

    with _get_db() as con:
        if not con.execute("SELECT 1 FROM deals_publicados WHERE deal_id = ?", (deal_id,)).fetchone():
            return JSONResponse(status_code=404, content={"error": "Deal no encontrado"})
        con.execute(
            "INSERT OR IGNORE INTO favorites (user_id, deal_id, created_at) VALUES (?, ?, ?)",
            (payload["sub"], deal_id, datetime.now(timezone.utc).isoformat()),
        )
        con.commit()
    return {"saved": True, "deal_id": deal_id}


@app.delete("/api/user/favorites/{deal_id}")
def remove_favorite(deal_id: str, request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})

    with _get_db() as con:
        con.execute("DELETE FROM favorites WHERE user_id = ? AND deal_id = ?",
                    (payload["sub"], deal_id))
        con.commit()
    return {"removed": True, "deal_id": deal_id}


# ══════════════════════════════════════════════════════════════════════════════
# "PARA TI" — preferencias del usuario + vinculación con el bot de Telegram
#
# La web filtra en cliente con la MISMA lógica que el resto de filtros (para no
# duplicar las regex de categoría en Python). Aquí solo se guardan/leen las
# preferencias y se gestiona el enlace con Telegram; el resumen diario lo manda
# scripts/telegram_para_ti.py leyendo esta tabla.
# ══════════════════════════════════════════════════════════════════════════════

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
# Path secreto del webhook: Telegram es el único que debe poder llamarlo.
TG_WEBHOOK_SECRET = os.getenv("TG_WEBHOOK_SECRET", "")

_PREFS_DEFAULT = {
    "cats": [], "subcats": {}, "stores": [],
    "precio_min": 0, "precio_max": None,
    "tg_enabled": True, "tg_linked": False,
    "email_enabled": False, "email_freq": "semanal", "email_dias": [0],
}

# Frecuencias válidas del boletín. 'dias' = el usuario marca los días concretos.
_EMAIL_FREQS = ("diario", "semanal", "alternos", "dias")


class PrefsBody(BaseModel):
    cats:          Optional[list]  = None
    subcats:       Optional[dict]  = None
    stores:        Optional[list]  = None
    precio_min:    Optional[float] = None
    precio_max:    Optional[float] = None
    tg_enabled:    Optional[bool]  = None
    email_enabled: Optional[bool]  = None
    email_freq:    Optional[str]   = None
    email_dias:    Optional[list]  = None


def _normalizar_subcats(raw) -> dict:
    """
    {categoria: [subcat, ...]} — se puede elegir más de una subcategoría por
    categoría. Acepta también el formato antiguo ({categoria: "subcat"}) para no
    romper las preferencias ya guardadas. Lista vacía o "todas" = sin filtrar.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list] = {}
    for k, v in list(raw.items())[:20]:
        key = str(k)[:40]
        if isinstance(v, list):
            vals = [str(x)[:40] for x in v if isinstance(x, (str, int))][:20]
        elif isinstance(v, (str, int)):
            vals = [str(v)[:40]]                      # formato antiguo: una sola
        else:
            continue
        vals = [x for x in dict.fromkeys(vals) if x and x != "todas"]
        if vals:
            out[key] = vals
    return out


def _prefs_row_to_dict(row) -> dict:
    if not row:
        return dict(_PREFS_DEFAULT)
    def _j(txt, fallback):
        try:
            v = json.loads(txt or "")
            return v if isinstance(v, type(fallback)) else fallback
        except Exception:
            return fallback
    return {
        "cats":       _j(row["cats"], []),
        "subcats":    _normalizar_subcats(_j(row["subcats"], {})),
        "stores":     _j(row["stores"], []),
        "precio_min": row["precio_min"] or 0,
        "precio_max": row["precio_max"],
        "tg_enabled": bool(row["tg_enabled"]),
        "tg_linked":  bool(row["tg_chat_id"]),
        "email_enabled": bool(_col(row, "email_enabled", 0)),
        "email_freq":    (_col(row, "email_freq", "semanal") or "semanal"),
        "email_dias":    _normalizar_dias(_j(_col(row, "email_dias", "[0]"), [])),
    }


def _col(row, nombre, defecto):
    """Lee una columna que puede no existir aún (instalación sin migrar)."""
    try:
        v = row[nombre]
    except (IndexError, KeyError):
        return defecto
    return defecto if v is None else v


def _normalizar_dias(raw) -> list:
    """Días de la semana como enteros 0-6 (0 = lunes), ordenados y sin repetir."""
    out = []
    for x in (raw if isinstance(raw, list) else []):
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= n <= 6:
            out.append(n)
    return sorted(dict.fromkeys(out))


def _get_prefs(user_id: str) -> dict:
    with _get_db() as con:
        row = con.execute("SELECT * FROM user_prefs WHERE user_id = ?", (user_id,)).fetchone()
    return _prefs_row_to_dict(row)


@app.get("/api/user/prefs")
def get_user_prefs(request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    return _get_prefs(payload["sub"])


@app.put("/api/user/prefs")
def put_user_prefs(body: PrefsBody, request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    uid  = payload["sub"]
    ahora = datetime.now(timezone.utc).isoformat()
    cur  = _get_prefs(uid)

    cats    = body.cats    if body.cats    is not None else cur["cats"]
    subcats = body.subcats if body.subcats is not None else cur["subcats"]
    stores  = body.stores  if body.stores  is not None else cur["stores"]
    pmin    = body.precio_min if body.precio_min is not None else cur["precio_min"]
    pmax    = body.precio_max if body.precio_max is not None else cur["precio_max"]
    tg_en   = body.tg_enabled if body.tg_enabled is not None else cur["tg_enabled"]
    mail_on = body.email_enabled if body.email_enabled is not None else cur["email_enabled"]
    freq    = body.email_freq    if body.email_freq    is not None else cur["email_freq"]
    dias    = body.email_dias    if body.email_dias    is not None else cur["email_dias"]

    freq = freq if freq in _EMAIL_FREQS else "semanal"
    dias = _normalizar_dias(dias)
    # 'semanal' manda un solo día y 'dias' necesita al menos uno: sin esto el
    # boletín quedaría activado pero no le tocaría nunca, que es peor que no tenerlo.
    if freq == "semanal":
        dias = dias[:1] or [0]
    elif freq == "dias" and not dias:
        freq = "semanal"
        dias = [0]

    # Saneado: listas de strings cortas, precios no negativos y coherentes
    cats    = [str(c)[:40] for c in cats   if isinstance(c, (str, int))][:40]
    stores  = [str(s)[:60] for s in stores if isinstance(s, (str, int))][:60]
    subcats = _normalizar_subcats(subcats)
    try:    pmin = max(0.0, float(pmin or 0))
    except Exception: pmin = 0.0
    if pmax is not None:
        try:    pmax = max(0.0, float(pmax))
        except Exception: pmax = None
    if pmax is not None and pmax < pmin:
        pmin, pmax = pmax, pmin

    with _get_db() as con:
        con.execute("""
            INSERT INTO user_prefs (user_id, cats, subcats, stores, precio_min, precio_max,
                                    tg_enabled, email_enabled, email_freq, email_dias, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                cats=excluded.cats, subcats=excluded.subcats, stores=excluded.stores,
                precio_min=excluded.precio_min, precio_max=excluded.precio_max,
                tg_enabled=excluded.tg_enabled, email_enabled=excluded.email_enabled,
                email_freq=excluded.email_freq, email_dias=excluded.email_dias,
                updated_at=excluded.updated_at
        """, (uid, json.dumps(cats, ensure_ascii=False), json.dumps(subcats, ensure_ascii=False),
              json.dumps(stores, ensure_ascii=False), pmin, pmax, 1 if tg_en else 0,
              1 if mail_on else 0, freq, json.dumps(dias), ahora))
        con.commit()
    return _get_prefs(uid)


# ── Boletín: baja en un clic ──────────────────────────────────────────────────
# El enlace va en cada correo y NO puede pedir iniciar sesión: quien quiere darse
# de baja no va a loguearse para conseguirlo, marca el correo como spam. El token
# es un HMAC del user_id, así que no se puede dar de baja a otro adivinando su id.

def firmar_baja(user_id: str) -> str:
    firma = _hmac.new(JWT_SECRET.encode(), f"baja:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{user_id}.{firma}"


@app.get("/api/newsletter/baja")
def baja_newsletter(t: str = ""):
    uid, _, firma = (t or "").partition(".")
    esperada = _hmac.new(JWT_SECRET.encode(), f"baja:{uid}".encode(), hashlib.sha256).hexdigest()[:32]
    if not uid or not _hmac.compare_digest(firma, esperada):
        return HTMLResponse(_pagina_baja("Este enlace no es válido.", ok=False), status_code=400)
    with _get_db() as con:
        con.execute("UPDATE user_prefs SET email_enabled = 0, updated_at = ? WHERE user_id = ?",
                    (datetime.now(timezone.utc).isoformat(), uid))
        con.commit()
    return HTMLResponse(_pagina_baja("Listo. No volverás a recibir el boletín «Para ti»."))


def _pagina_baja(mensaje: str, ok: bool = True) -> str:
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Boletín · Flipazo</title>
<style>body{{font-family:system-ui,sans-serif;background:#FEFEF8;color:#111827;display:flex;
min-height:100vh;align-items:center;justify-content:center;margin:0;padding:24px}}
.c{{max-width:420px;text-align:center}}h1{{font-size:20px;margin:0 0 10px}}
p{{color:#6B7280;line-height:1.5;margin:0 0 20px}}
a{{display:inline-block;background:#F52834;color:#fff;text-decoration:none;font-weight:700;
padding:11px 20px;border-radius:9999px}}</style></head><body><div class="c">
<h1>{'👋 Hasta luego' if ok else '⚠️ Enlace no válido'}</h1><p>{mensaje}</p>
<a href="https://flipazo.es">Volver a Flipazo</a></div></body></html>"""


# ── Telegram: vinculación por código ──────────────────────────────────────────

_tg_bot_username = None

def _tg_username() -> str:
    """Nombre del bot (para construir el deep link). Se cachea tras el primer getMe."""
    global _tg_bot_username
    if _tg_bot_username is not None:
        return _tg_bot_username
    _tg_bot_username = ""
    if TELEGRAM_TOKEN:
        try:
            r = _http.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getMe", timeout=8)
            if r.ok:
                _tg_bot_username = r.json().get("result", {}).get("username", "") or ""
        except Exception:
            pass
    return _tg_bot_username


def _tg_send(chat_id: str, texto: str, markup: dict | None = None) -> bool:
    if not TELEGRAM_TOKEN or not chat_id:
        return False
    try:
        data = {"chat_id": chat_id, "text": texto,
                "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            data["reply_markup"] = json.dumps(markup)
        r = _http.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                       data=data, timeout=12)
        return r.ok
    except Exception:
        return False


# ── Categorías elegibles desde el bot ─────────────────────────────────────────
# Mismos ids que CATEGORIAS en index.html: las preferencias son las MISMAS que las
# de la web, así que lo que elija aquí se ve allí y al revés. "herramientas" está
# oculta en la web y "todas" no es una categoría, así que no salen.
# Nombres como los departamentos de Amazon (29-nov). Mascotas no se ofrece mientras
# no tenga ofertas, pero sigue siendo válida para quien ya la tenía elegida.
_CATS_BOT = [
    ("tecnologia", "Electrónica"), ("moda", "Moda"), ("deportes", "Deportes y aire libre"),
    ("hogar", "Hogar y cocina"), ("belleza", "Belleza"), ("juguetes", "Juguetes y juegos"),
    ("mascotas", "Mascotas"),
]
_CATS_VALIDAS = {c for c, _ in _CATS_BOT}
_CAT_LABEL = dict(_CATS_BOT)

# El pipeline guarda algunas categorías con más detalle del que la web enseña
# (1.083 deals son "calzado" y 361 "low_cost"). Sin esto, quien elija Moda no
# vería ni una zapatilla, que es justo lo que más publicamos.
_CAT_ALIAS = {"calzado": {"moda", "deportes"}, "low_cost": set(), "otras": set()}


def _cat_encaja(cat_deal: str, elegidas: list) -> bool:
    if not elegidas:
        return True                       # sin filtro = todo
    cat = (cat_deal or "").strip()
    if cat in _CAT_ALIAS:
        return bool(_CAT_ALIAS[cat] & set(elegidas))
    return cat in elegidas


def _teclado_categorias(elegidas: list) -> dict:
    """Dos columnas de interruptores + fila de acciones. El estado se ve en el
    propio botón, así que no hace falta explicar nada."""
    filas, fila = [], []
    for cid, label in _CATS_BOT:
        marca = "✅" if cid in elegidas else "▫️"
        fila.append({"text": f"{marca} {label}", "callback_data": f"c:{cid}"})
        if len(fila) == 2:
            filas.append(fila); fila = []
    if fila:
        filas.append(fila)
    filas.append([
        {"text": "🔄 Todas", "callback_data": "c:_todas"},
        {"text": "✔️ Listo", "callback_data": "c:_fin"},
    ])
    return {"inline_keyboard": filas}


def _texto_intereses(elegidas: list) -> str:
    if elegidas:
        nombres = ", ".join(_CAT_LABEL.get(c, c) for c in elegidas)
        cuerpo = f"Ahora mismo te mando: <b>{nombres}</b>."
    else:
        cuerpo = "Ahora mismo te mando <b>todas las categorías</b>."
    return (f"⚙️ <b>Tus intereses</b>\n\n{cuerpo}\n\n"
            f"Toca una categoría para activarla o quitarla.")


def _prefs_de_chat(chat_id: str):
    """Devuelve (user_id, prefs) del chat vinculado, o (None, None)."""
    with _get_db() as con:
        row = con.execute("SELECT user_id FROM user_prefs WHERE tg_chat_id = ? "
                          "AND COALESCE(tg_chat_id,'') != ''", (chat_id,)).fetchone()
    if not row:
        return None, None
    return row["user_id"], _get_prefs(row["user_id"])


def _guardar_cats(user_id: str, cats: list) -> None:
    with _get_db() as con:
        con.execute("UPDATE user_prefs SET cats = ?, updated_at = ? WHERE user_id = ?",
                    (json.dumps(cats, ensure_ascii=False),
                     datetime.now(timezone.utc).isoformat(), user_id))
        con.commit()


def _tg_editar(chat_id: str, message_id: int, texto: str, markup: dict | None = None) -> None:
    try:
        data = {"chat_id": chat_id, "message_id": message_id, "text": texto,
                "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            data["reply_markup"] = json.dumps(markup)
        _http.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageText",
                   data=data, timeout=12)
    except Exception:
        pass


def _tg_responder_boton(cb_id: str, texto: str = "") -> None:
    """Telegram deja el botón 'cargando' hasta que se contesta al callback."""
    try:
        _http.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery",
                   data={"callback_query_id": cb_id, "text": texto}, timeout=8)
    except Exception:
        pass


def _ofertas_para(prefs: dict, limite: int = 5) -> list:
    """Los mejores chollos vivos que encajan con sus preferencias."""
    cats   = prefs.get("cats") or []
    stores = prefs.get("stores") or []
    pmin   = prefs.get("precio_min") or 0
    pmax   = prefs.get("precio_max")
    with _get_db() as con:
        filas = con.execute("""
            SELECT deal_id, titulo, tienda, precio, precio_original, descuento_pct,
                   COALESCE(categoria,'') AS categoria
            FROM deals_publicados
            WHERE COALESCE(expirado,0) = 0
              AND publicado_en > datetime('now','-7 day')
            ORDER BY descuento_pct DESC, publicado_en DESC
            LIMIT 400
        """).fetchall()
    out = []
    for d in filas:
        if not _cat_encaja(d["categoria"], cats):
            continue
        if stores and d["tienda"] not in stores:
            continue
        p = d["precio"] or 0
        if pmin and p < pmin:
            continue
        if pmax is not None and p > pmax:
            continue
        out.append(d)
        if len(out) >= limite:
            break
    return out


def _fmt_eur(v) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


@app.post("/api/user/telegram/link")
def telegram_link(request: Request):
    """Genera (o reutiliza) el código de vinculación y devuelve el deep link del bot."""
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    uid   = payload["sub"]
    ahora = datetime.now(timezone.utc).isoformat()

    with _get_db() as con:
        row  = con.execute("SELECT tg_code FROM user_prefs WHERE user_id = ?", (uid,)).fetchone()
        code = (row["tg_code"] if row else "") or secrets.token_urlsafe(9).replace("-", "_")
        con.execute("""
            INSERT INTO user_prefs (user_id, tg_code, updated_at) VALUES (?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET tg_code=excluded.tg_code, updated_at=excluded.updated_at
        """, (uid, code, ahora))
        con.commit()

    user = _tg_username()
    if not user:
        return JSONResponse(status_code=503,
                            content={"error": "Bot de Telegram no disponible ahora mismo"})
    return {"url": f"https://t.me/{user}?start={code}", "bot": user, "code": code}


@app.post("/api/user/telegram/unlink")
def telegram_unlink(request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})
    with _get_db() as con:
        con.execute("UPDATE user_prefs SET tg_chat_id='', updated_at=? WHERE user_id=?",
                    (datetime.now(timezone.utc).isoformat(), payload["sub"]))
        con.commit()
    return {"unlinked": True}


@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request):
    """Recibe los mensajes del bot. Solo /start <código>, /stop y /ayuda."""
    if not TG_WEBHOOK_SECRET or not _hmac.compare_digest(secret, TG_WEBHOOK_SECRET):
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    try:
        upd = await request.json()
    except Exception:
        return {"ok": True}

    # ── Pulsaciones de botón (selector de categorías) ─────────────────────────
    cb = upd.get("callback_query")
    if cb:
        cb_id   = cb.get("id", "")
        chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id") or "")
        msg_id  = (cb.get("message") or {}).get("message_id")
        dato    = (cb.get("data") or "")
        if not chat_id or not dato.startswith("c:"):
            _tg_responder_boton(cb_id)
            return {"ok": True}
        uid, prefs = _prefs_de_chat(chat_id)
        if not uid:
            _tg_responder_boton(cb_id, "Vincula tu cuenta primero")
            return {"ok": True}
        cats = [c for c in (prefs.get("cats") or []) if c in _CATS_VALIDAS]
        accion = dato[2:]
        if accion == "_fin":
            _tg_responder_boton(cb_id, "Guardado")
            _tg_editar(chat_id, msg_id, _texto_intereses(cats).replace(
                "Toca una categoría para activarla o quitarla.",
                "Cambia esto cuando quieras con /intereses."))
            return {"ok": True}
        if accion == "_todas":
            cats = []
        elif accion in _CATS_VALIDAS:
            cats = [c for c in cats if c != accion] if accion in cats else cats + [accion]
        _guardar_cats(uid, cats)
        _tg_responder_boton(cb_id)
        _tg_editar(chat_id, msg_id, _texto_intereses(cats), _teclado_categorias(cats))
        return {"ok": True}

    msg     = upd.get("message") or upd.get("edited_message") or {}
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    texto   = (msg.get("text") or "").strip()
    if not chat_id or not texto:
        return {"ok": True}

    ahora = datetime.now(timezone.utc).isoformat()

    if texto.startswith("/start"):
        partes = texto.split(maxsplit=1)
        code   = partes[1].strip() if len(partes) > 1 else ""
        if not code:
            _tg_send(chat_id, "Para recibir tus ofertas, entra en <b>flipazo.es</b> → Para ti "
                              "y pulsa «Conectar con Telegram».")
            return {"ok": True}
        with _get_db() as con:
            row = con.execute("SELECT user_id FROM user_prefs WHERE tg_code = ?", (code,)).fetchone()
            if not row:
                _tg_send(chat_id, "Ese enlace ya no es válido. Genera uno nuevo desde flipazo.es → Para ti.")
                return {"ok": True}
            # Un chat de Telegram solo puede estar vinculado a una cuenta
            con.execute("UPDATE user_prefs SET tg_chat_id='' WHERE tg_chat_id = ?", (chat_id,))
            con.execute("UPDATE user_prefs SET tg_chat_id=?, tg_enabled=1, updated_at=? WHERE user_id=?",
                        (chat_id, ahora, row["user_id"]))
            con.commit()
            prefs = _get_prefs(row["user_id"])
        cats = ", ".join(prefs["cats"]) if prefs["cats"] else "todas las categorías"
        _tg_send(chat_id,
                 "✅ <b>Cuenta vinculada.</b>\n\n"
                 f"Cada día te mando un resumen con los mejores chollos de: <b>{cats}</b>.\n\n"
                 "Cambia tus intereses en flipazo.es → Para ti.\n"
                 "Escribe /stop cuando quieras dejar de recibirlos.")
        return {"ok": True}

    if texto.startswith("/stop"):
        with _get_db() as con:
            con.execute("UPDATE user_prefs SET tg_enabled=0, updated_at=? WHERE tg_chat_id=?", (ahora, chat_id))
            con.commit()
        _tg_send(chat_id, "🔕 Listo, no te mando más resúmenes. Escribe /start para volver a activarlos.")
        return {"ok": True}

    # ── /intereses — elegir categorías sin salir de Telegram ──────────────────
    if texto.startswith("/intereses") or texto.startswith("/categorias"):
        uid, prefs = _prefs_de_chat(chat_id)
        if not uid:
            _tg_send(chat_id, "Primero vincula tu cuenta desde <b>flipazo.es → Para ti</b>.")
            return {"ok": True}
        cats = [c for c in (prefs.get("cats") or []) if c in _CATS_VALIDAS]
        _tg_send(chat_id, _texto_intereses(cats), _teclado_categorias(cats))
        return {"ok": True}

    # ── /ofertas — lo suyo, bajo demanda ──────────────────────────────────────
    if texto.startswith("/ofertas") or texto.startswith("/chollos"):
        uid, prefs = _prefs_de_chat(chat_id)
        if not uid:
            _tg_send(chat_id, "Primero vincula tu cuenta desde <b>flipazo.es → Para ti</b>.")
            return {"ok": True}
        deals = _ofertas_para(prefs)
        if not deals:
            _tg_send(chat_id, "Ahora mismo no hay nada que encaje con lo tuyo.\n\n"
                              "Prueba a ampliar categorías con /intereses.")
            return {"ok": True}
        partes = ["🔥 <b>Lo tuyo de esta semana</b>\n"]
        for d in deals:
            pct  = d["descuento_pct"] or 0
            ori  = (f" <s>{_fmt_eur(d['precio_original'])}</s>"
                    if (d["precio_original"] or 0) > (d["precio"] or 0) else "")
            partes.append(
                f"<b>−{pct}%</b> · {(d['titulo'] or '')[:70]}\n"
                f"<b>{_fmt_eur(d['precio'] or 0)}</b>{ori} · {d['tienda']}\n"
                f"https://www.flipazo.es/r/{d['deal_id']}?canal=telegram_ofertas\n")
        _tg_send(chat_id, "\n".join(partes))
        return {"ok": True}

    # ── /pausar — parar sin darse de baja ─────────────────────────────────────
    if texto.startswith("/pausar"):
        with _get_db() as con:
            con.execute("UPDATE user_prefs SET tg_enabled=0, updated_at=? WHERE tg_chat_id=?",
                        (ahora, chat_id))
            con.commit()
        _tg_send(chat_id, "⏸️ Pausado. No te mando el resumen diario.\n\n"
                          "Sigues vinculado y con tus intereses guardados: escribe "
                          "/start cuando quieras retomarlo, o /ofertas para mirar sin esperar.")
        return {"ok": True}

    _tg_send(chat_id,
             "Puedo hacer esto:\n\n"
             "/ofertas — lo tuyo de esta semana, ahora mismo\n"
             "/intereses — elegir qué categorías te mando\n"
             "/pausar — parar el resumen sin darte de baja\n"
             "/stop — dejar de recibir\n\n"
             "El resto de filtros (tiendas y precio) están en flipazo.es → Para ti.")
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# NEWSLETTER
# ══════════════════════════════════════════════════════════════════════════════

@app.patch("/api/user/newsletter")
def toggle_newsletter(body: NewsletterBody, request: Request):
    payload = _require_user(request)
    if not payload:
        return JSONResponse(status_code=401, content={"error": "No autenticado"})

    with _get_db() as con:
        con.execute("UPDATE users SET newsletter = ? WHERE id = ?",
                    (1 if body.subscribed else 0, payload["sub"]))
        con.commit()
    return {"newsletter": body.subscribed}


# ══════════════════════════════════════════════════════════════════════════════
# BLOG — público
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/blog")
def list_blog_posts(limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    """Devuelve posts publicados ordenados del más reciente al más antiguo."""
    with _get_db() as con:
        rows = con.execute(
            "SELECT id, slug, titulo, resumen, imagen_url, created_at, updated_at, "
            "meta_description, tags, og_title, schema_type "
            "FROM blog_posts WHERE publicado = 1 ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset)
        ).fetchall()
        total = con.execute("SELECT COUNT(*) FROM blog_posts WHERE publicado = 1").fetchone()[0]
    return {"posts": [dict(r) for r in rows], "total": total}


@app.get("/blog/{slug}")
def get_blog_post(slug: str):
    """Devuelve un post por slug (solo si está publicado)."""
    with _get_db() as con:
        row = con.execute(
            "SELECT * FROM blog_posts WHERE slug = ? AND publicado = 1", (slug,)
        ).fetchone()
    if not row:
        return JSONResponse(status_code=404, content={"error": "Post no encontrado"})
    return dict(row)


# ══════════════════════════════════════════════════════════════════════════════
# BLOG — admin
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/admin/blog")
def admin_list_blog(request: Request):
    """Lista todos los posts con contenido completo (publicados + borradores). Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    with _get_db() as con:
        rows = con.execute(
            "SELECT id, slug, titulo, resumen, contenido, imagen_url, publicado, "
            "created_at, updated_at, meta_description, tags, og_title, schema_type "
            "FROM blog_posts ORDER BY created_at DESC"
        ).fetchall()
    return {"posts": [dict(r) for r in rows]}


@app.post("/admin/blog")
def create_blog_post(body: BlogPostBody, request: Request):
    """Crea un nuevo post. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _get_db() as con:
            cur = con.execute(
                "INSERT INTO blog_posts "
                "(slug, titulo, resumen, contenido, imagen_url, publicado, created_at, updated_at, "
                "meta_description, tags, og_title, schema_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (body.slug, body.titulo, body.resumen, body.contenido,
                 body.imagen_url, 1 if body.publicado else 0, now, now,
                 body.meta_description, body.tags, body.og_title, body.schema_type or "Article")
            )
            con.commit()
            post_id = cur.lastrowid
    except Exception as e:
        if "UNIQUE" in str(e):
            return JSONResponse(status_code=409, content={"error": f"El slug '{body.slug}' ya existe"})
        return JSONResponse(status_code=500, content={"error": str(e)})
    return {"id": post_id, "slug": body.slug, "created_at": now}


@app.put("/admin/blog/{post_id}")
def update_blog_post(post_id: int, body: BlogPostBody, request: Request):
    """Actualiza un post existente. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    now = datetime.now(timezone.utc).isoformat()
    with _get_db() as con:
        updated = con.execute(
            "UPDATE blog_posts SET slug=?, titulo=?, resumen=?, contenido=?, "
            "imagen_url=?, publicado=?, updated_at=?, "
            "meta_description=?, tags=?, og_title=?, schema_type=? WHERE id=?",
            (body.slug, body.titulo, body.resumen, body.contenido,
             body.imagen_url, 1 if body.publicado else 0, now,
             body.meta_description, body.tags, body.og_title, body.schema_type or "Article",
             post_id)
        ).rowcount
        con.commit()
    if not updated:
        return JSONResponse(status_code=404, content={"error": "Post no encontrado"})
    return {"id": post_id, "updated_at": now}


@app.delete("/admin/blog/{post_id}")
def delete_blog_post(post_id: int, request: Request):
    """Elimina un post. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    with _get_db() as con:
        deleted = con.execute("DELETE FROM blog_posts WHERE id = ?", (post_id,)).rowcount
        con.commit()
    if not deleted:
        return JSONResponse(status_code=404, content={"error": "Post no encontrado"})
    return {"deleted": True, "id": post_id}


# ══════════════════════════════════════════════════════════════════════════════
# PÁGINAS ESTÁTICAS EDITABLES (Sobre, etc.)
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/paginas/{slug}")
def get_pagina_public(slug: str):
    """Devuelve el contenido JSON de una página editable (público)."""
    with _get_db() as con:
        row = con.execute("SELECT content FROM paginas WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return JSONResponse(status_code=404, content={"error": "Página no encontrada"})
    import json as _json
    try:
        return {"slug": slug, "content": _json.loads(row["content"])}
    except Exception:
        return {"slug": slug, "content": {}}


@app.get("/admin/paginas/{slug}")
def get_pagina_admin(slug: str, request: Request):
    """Lee el contenido de una página editable. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    with _get_db() as con:
        row = con.execute("SELECT content, updated_at FROM paginas WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return {"slug": slug, "content": {}, "updated_at": ""}
    import json as _json
    try:
        return {"slug": slug, "content": _json.loads(row["content"]), "updated_at": row["updated_at"]}
    except Exception:
        return {"slug": slug, "content": {}, "updated_at": ""}


@app.put("/admin/paginas/{slug}")
async def put_pagina_admin(slug: str, request: Request):
    """Guarda el contenido JSON de una página editable. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    import json as _json
    body = await request.json()
    content = body.get("content", {})
    now = datetime.utcnow().isoformat()
    with _get_db() as con:
        con.execute(
            "INSERT INTO paginas (slug, content, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
            (slug, _json.dumps(content, ensure_ascii=False), now)
        )
        con.commit()
    return {"slug": slug, "updated_at": now}


@app.get("/admin/users")
def admin_users(request: Request, limit: int = 100, offset: int = 0, q: str = ""):
    """Lista de usuarios registrados. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    with _get_db() as con:
        if q:
            pattern = f"%{q}%"
            rows = con.execute(
                """SELECT id, email, name, avatar_url, provider, premium,
                          newsletter, email_verified, created_at, last_login
                   FROM users
                   WHERE email LIKE ? OR name LIKE ?
                   ORDER BY created_at DESC LIMIT ? OFFSET ?""",
                (pattern, pattern, limit, offset)
            ).fetchall()
            total = con.execute(
                "SELECT COUNT(*) FROM users WHERE email LIKE ? OR name LIKE ?",
                (pattern, pattern)
            ).fetchone()[0]
        else:
            rows = con.execute(
                """SELECT id, email, name, avatar_url, provider, premium,
                          newsletter, email_verified, created_at, last_login
                   FROM users ORDER BY created_at DESC LIMIT ? OFFSET ?""",
                (limit, offset)
            ).fetchall()
            total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    cols = ["id", "email", "name", "avatar_url", "provider", "premium",
            "newsletter", "email_verified", "created_at", "last_login"]
    users = [dict(zip(cols, r)) for r in rows]
    return {"users": users, "total": total, "limit": limit, "offset": offset}


# ── WhatsApp Cloud API — webhook opt-in ────────────────────────────────────────

@app.get("/wa/webhook")
def wa_webhook_verify(request: Request):
    """Verificación del webhook por parte de Meta. GET con hub.challenge."""
    mode      = request.query_params.get("hub.mode")
    token     = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    if mode == "subscribe" and token == WA_VERIFY_TOKEN:
        return Response(content=challenge, media_type="text/plain")
    return JSONResponse(status_code=403, content={"error": "Token inválido"})


# ── Bot WhatsApp: deals por categoría a demanda ("envía CHOLLO al 2020") ───────
# trigger = lo que el usuario escribe; deal = patrón para encontrar deals; cat = columna categoria.
_WA_CATS = [
    {"nombre": "Bicicletas", "emoji": "🚲",
     "trigger": _re.compile(r'\b(bici|bicicleta|mtb|gravel|e-?bike|ciclism)', _re.I),
     "deal":    _re.compile(r'\b(bici|bicicleta|mtb|gravel|e-?bike|ebike)\b', _re.I),
     "tiendas": {"Mammoth Bikes"}},
    {"nombre": "Videojuegos", "emoji": "🎮",
     "trigger": _re.compile(r'\b(videojuego|video\s?juego|juego|gaming|consola|ps5|ps4|xbox|nintendo|switch)', _re.I),
     "deal":    _re.compile(r'\b(ps5|ps4|playstation|xbox|nintendo|switch|dualsense|mando|consola|gaming|videojuego)\b', _re.I),
     "tiendas": set()},
    {"nombre": "Televisores", "emoji": "📺",
     "trigger": _re.compile(r'\b(tv|tele|televis|smart\s?tv)', _re.I),
     "deal":    _re.compile(r'\b(tv|televisor|oled|qled|smart\s?tv|proyector)\b', _re.I),
     "tiendas": set()},
    {"nombre": "Audio", "emoji": "🎧",
     "trigger": _re.compile(r'\b(audio|auricular|cascos|altavoz|sonido|airpods)', _re.I),
     "deal":    _re.compile(r'\b(auricular|cascos|altavoz|barra de sonido|airpods|earbuds|soundbar)\b', _re.I),
     "tiendas": set()},
    {"nombre": "Hogar", "emoji": "🏠",
     "trigger": _re.compile(r'\b(hogar|casa|cocina|electrodom)', _re.I),
     "deal":    _re.compile(r'\b(aspirador|robot|cafetera|freidora|air.?fryer|batidora|microondas|sart[eé]n|olla|plancha|colch[oó]n|sof[aá]|exprimidor|tostador|licuadora|lavadora|secadora|nevera|frigor[ií]fico|horno|vitrocer)', _re.I),
     "cat": "hogar", "tiendas": set()},
    {"nombre": "Tecnología", "emoji": "💻",
     "trigger": _re.compile(r'\b(tecnolog|tech|inform[aá]tic|ordenador|gadget|m[oó]vil|port[aá]til|tablet)', _re.I),
     "deal":    _re.compile(r'\b(port[aá]til|laptop|m[oó]vil|smartphone|tablet|monitor|teclado|rat[oó]n|smartwatch|ssd|disco duro|router|webcam|impresora|gr[aá]fica|procesador)\b', _re.I),
     "cat": "tecnologia", "tiendas": {"PcComponentes", "PCBox"}},
    {"nombre": "Deportes", "emoji": "⚽",
     "trigger": _re.compile(r'\b(deporte|fitness|gym|running|correr|monta[ñn]a|outdoor)', _re.I),
     "deal":    _re.compile(r'\b(mancuerna|fitness|running|trekking|monta[ñn]a|nataci[oó]n|f[uú]tbol|camping|mochila)', _re.I),
     "cat": "deportes", "tiendas": {"Decathlon", "PrivateSportShop"}},
    {"nombre": "Belleza y cuidado", "emoji": "💄",
     "trigger": _re.compile(r'\b(belleza|cuidado|perfum|cosm[eé]tic|maquillaje|peluquer)', _re.I),
     "deal":    _re.compile(r'\b(perfume|colonia|maquillaje|afeitadora|depiladora|secador|plancha de pelo|cepillo dental|crema|s[eé]rum)', _re.I),
     "cat": "belleza", "tiendas": set()},
    {"nombre": "Juguetes", "emoji": "🧸",
     "trigger": _re.compile(r'\b(juguete|jugar|peque|infantil)', _re.I),
     "deal":    _re.compile(r'\b(lego|playmobil|mu[ñn]eca|juguete|puzzle|juego de mesa|hot wheels|nerf|barbie|funko)', _re.I),
     "cat": "juguetes", "tiendas": {"ToysRus"}},
    {"nombre": "Herramientas", "emoji": "🔧",
     "trigger": _re.compile(r'\b(herramienta|bricolaje|taladr|brico)', _re.I),
     "deal":    _re.compile(r'\b(taladro|atornillador|makita|dewalt|sierra|lijadora|amoladora|destornillador|caja de herramienta)', _re.I),
     "tiendas": set()},
]
_WA_STOP = {"los","las","una","unos","unas","del","para","con","que","las","mejores","ofertas",
            "oferta","chollos","chollo","deals","deal","quiero","dame","enviame","envíame","busco",
            "tienes","hay","algun","algún","alguna","mas","más","por","favor"}

def _wa_buscar_deals(texto: str):
    """Devuelve (nombre, emoji, [rows]) según la categoría pedida, o búsqueda libre."""
    cat = next((c for c in _WA_CATS if c["trigger"].search(texto)), None)
    with _get_db() as con:
        rows = con.execute(
            "SELECT deal_id, titulo, precio, precio_original, descuento_pct, tienda, COALESCE(categoria,'') AS categoria "
            "FROM deals_publicados WHERE COALESCE(expirado,0)=0 ORDER BY publicado_en DESC LIMIT 700"
        ).fetchall()
    if cat:
        vistos, out = set(), []
        # Pasada 1: coincidencias precisas (título o tienda específica)
        for r in rows:
            if cat["deal"].search(r["titulo"] or "") or r["tienda"] in cat["tiendas"]:
                out.append(r); vistos.add(r["deal_id"])
                if len(out) >= 5:
                    break
        # Pasada 2: rellenar con la columna categoria si faltan
        if len(out) < 5 and cat.get("cat"):
            for r in rows:
                if r["deal_id"] not in vistos and r["categoria"] == cat["cat"]:
                    out.append(r)
                    if len(out) >= 5:
                        break
        return (cat["nombre"], cat["emoji"], out)
    # Sin categoría conocida → búsqueda libre por las palabras del mensaje
    palabras = [w for w in _re.findall(r'[a-zñáéíóú0-9]{3,}', texto.lower()) if w not in _WA_STOP]
    if palabras:
        out = []
        for r in rows:
            tl = (r["titulo"] or "").lower()
            if any(w in tl for w in palabras):
                out.append(r)
                if len(out) >= 5:
                    break
        if out:
            return ("tu búsqueda", "🔎", out)
    return None

def _wa_formatear_deals(nombre: str, emoji: str, deals: list) -> str:
    if not deals:
        return (f"{emoji} No tengo chollos de *{nombre}* ahora mismo 😕\n\n"
                "Prueba con: bicicletas, videojuegos, TV, audio, hogar, tecnología, "
                "deportes, belleza, juguetes o herramientas.")
    lineas = [f"{emoji} *Top {len(deals)} chollos de {nombre}:*", ""]
    for i, d in enumerate(deals, 1):
        precio = float(d["precio"] or 0)
        orig   = float(d["precio_original"] or 0)
        desc   = int(d["descuento_pct"] or 0)
        link   = f"https://www.flipazo.es/r/{d['deal_id']}?canal=whatsapp"
        precio_txt = (f"~{orig:.0f}€~ → *{precio:.2f}€*  (-{desc}%)" if orig > precio
                      else f"*{precio:.2f}€*")
        lineas.append(f"{i}. {(d['titulo'] or '')[:70]}")
        lineas.append(f"   {precio_txt}")
        lineas.append(f"   🛒 {link}")
        lineas.append("")
    lineas.append("_Pídeme otra categoría cuando quieras_ 😉")
    return "\n".join(lineas)

def _wa_ayuda() -> str:
    return ("👋 ¡Hola! Soy *Flipazo*, tu buscador de chollos verificados.\n\n"
            "📲 *Escríbeme una categoría* y te mando los 5 mejores chollos:\n"
            "🚲 bicicletas · 🎮 videojuegos · 📺 TV · 🎧 audio\n"
            "🏠 hogar · 💻 tecnología · ⚽ deportes · 💄 belleza\n"
            "🧸 juguetes · 🔧 herramientas\n\n"
            "O dime qué buscas (ej. _auriculares Sony_) y lo busco por ti.\n\n"
            "• *ALTA* → recibe los mejores deals del día\n"
            "• *BAJA* → darte de baja")


@app.post("/wa/webhook")
async def wa_webhook_message(request: Request):
    """
    Recibe mensajes entrantes de WhatsApp vía Meta webhook.
    Comandos reconocidos:
      ALTA   → suscribirse a alertas de deals
      BAJA   → desuscribirse
      (otro) → mensaje de bienvenida con instrucciones
    """
    try:
        body = await request.json()
        entry = body.get("entry", [{}])[0]
        changes = entry.get("changes", [{}])[0]
        value = changes.get("value", {})
        messages = value.get("messages", [])
        if not messages:
            return {"ok": True}

        msg = messages[0]
        from_number = msg.get("from", "")
        text_raw = (msg.get("text") or {}).get("body", "").strip()
        text = text_raw.upper()

        if not from_number:
            return {"ok": True}

        now = datetime.now(timezone.utc).isoformat()
        if text in ("ALTA", "SUSCRIBIR", "START"):
            with _get_db() as con:
                con.execute(
                    "INSERT INTO wa_suscriptores (telefono, alta_en, activo) "
                    "VALUES (?, ?, 1) ON CONFLICT(telefono) DO UPDATE SET activo=1, baja_en=NULL",
                    (from_number, now),
                )
            _wa_responder(from_number, "✅ ¡Suscrito a Flipazo!\n\nTe avisaremos de los mejores chollos del día.\nEscríbeme una categoría (ej. *videojuegos*) y te mando los 5 mejores. Para baja responde BAJA.")
        elif text in ("BAJA", "STOP", "UNSUBSCRIBE"):
            with _get_db() as con:
                con.execute(
                    "UPDATE wa_suscriptores SET activo=0, baja_en=? WHERE telefono=?",
                    (now, from_number),
                )
            _wa_responder(from_number, "✅ Dado de baja. Responde ALTA cuando quieras volver.")
        elif text in ("HOLA", "INFO", "AYUDA", "HELP", "MENU", "MENÚ"):
            _wa_responder(from_number, _wa_ayuda())
        else:
            # ¿Pide chollos de una categoría o una búsqueda?
            resultado = _wa_buscar_deals(text_raw)
            if resultado:
                nombre, emoji, deals = resultado
                _wa_responder(from_number, _wa_formatear_deals(nombre, emoji, deals))
            else:
                _wa_responder(from_number, _wa_ayuda())
        return {"ok": True}
    except Exception as e:
        print(f"❌ WA webhook error: {e}")
        return {"ok": True}  # siempre 200 para Meta


def _wa_responder(telefono: str, mensaje: str) -> None:
    """Envía un mensaje de respuesta vía WhatsApp Cloud API."""
    if not WA_PHONE_NUMBER_ID or not WA_TOKEN:
        return
    try:
        _http.post(
            f"https://graph.facebook.com/v20.0/{WA_PHONE_NUMBER_ID}/messages",
            headers={"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"},
            json={
                "messaging_product": "whatsapp",
                "to": telefono,
                "type": "text",
                "text": {"body": mensaje},
            },
            timeout=10,
        )
    except Exception:
        pass


@app.get("/admin/wa-suscriptores")
def admin_wa_suscriptores(request: Request):
    """Lista de suscriptores de WhatsApp. Requiere JWT admin."""
    if not _require_admin(request):
        return JSONResponse(status_code=401, content={"error": "No autorizado"})
    with _get_db() as con:
        rows = con.execute(
            "SELECT telefono, nombre, activo, alta_en, baja_en FROM wa_suscriptores ORDER BY alta_en DESC"
        ).fetchall()
    suscriptores = [
        {"telefono": r[0], "nombre": r[1], "activo": bool(r[2]), "alta_en": r[3], "baja_en": r[4]}
        for r in rows
    ]
    activos = sum(1 for s in suscriptores if s["activo"])
    return {"suscriptores": suscriptores, "total": len(suscriptores), "activos": activos}


# ══════════════════════════════════════════════════════════════════════════════
# "EN SU PRECIO MÍNIMO" — best sellers vigilados (scrapers/vigilados.py)
# Producto APARTE de los chollos: aquí no se exige el −40% y nunca se anuncia como
# "chollo". Se enseña el precio de hoy en cada tienda y el mínimo que hemos visto, y
# solo se dice "en su precio mínimo" cuando hay historial suficiente para afirmarlo.
# Las páginas /precio/<slug> las sirve Vercel en www.flipazo.es (rewrite) para Google.
# ══════════════════════════════════════════════════════════════════════════════
from html import escape as _h
from scrapers.vigilados import LISTA as _VIG_LISTA

_VIG_INFO = {s: {"nombre": n, "cat": c} for s, n, c, _r in _VIG_LISTA}
_VIG_CATS = {"moviles": "Móviles", "tablets": "Tablets y e-books", "audio": "Auriculares y altavoces",
             "relojes": "Relojes", "gaming": "Consolas y gaming", "tv": "TV y vídeo",
             "limpieza": "Aspiradores", "cocina": "Cocina", "cuidado": "Cuidado personal",
             "foto": "Foto y gadgets"}
_VIG_MIN_DIAS = 14          # antes de esto no se afirma "precio mínimo"
_VIG_FRESCO_DIAS = 3        # un precio más viejo no cuenta como "precio de hoy"
_VIG_BASE = "https://www.flipazo.es/precio"


def _vig_datos() -> dict:
    """{slug: {...}} con tiendas de hoy, serie diaria (mejor precio de cada día) y veredicto."""
    try:
        with _get_db() as con:
            filas = con.execute(
                "SELECT slug, tienda, fecha, precio, url, titulo, imagen FROM vigilados_precios "
                "WHERE fecha >= date('now','-400 days') ORDER BY fecha").fetchall()
    except sqlite3.OperationalError:
        return {}
    hoy = datetime.now(timezone.utc).date()
    eans: dict = {}
    try:
        with _get_db() as con:
            for slug_e, ean in con.execute("SELECT slug, ean FROM vigilados_ean ORDER BY ean"):
                eans.setdefault(slug_e, []).append(ean)
    except sqlite3.OperationalError:
        pass
    out: dict = {}
    for r in filas:
        if r["slug"] not in _VIG_INFO:
            continue
        d = out.setdefault(r["slug"], {"serie": {}, "ultimo": {}, "imagen": "", "por_tienda": {}})
        d["ultimo"][r["tienda"]] = dict(r)
        # "TodoConsolas · Segunda mano", "… · Reacondicionado": aparte. Ni mejor precio
        # ni gráfica: un usado más barato no dice nada del precio del producto nuevo.
        if " · " in (r["tienda"] or ""):
            continue
        dia = d["serie"].get(r["fecha"])
        d["serie"][r["fecha"]] = min(dia, r["precio"]) if dia else r["precio"]
        pt = d["por_tienda"].setdefault(r["tienda"], {})
        pt[r["fecha"]] = min(pt[r["fecha"]], r["precio"]) if r["fecha"] in pt else r["precio"]
        if r["imagen"] and (r["tienda"] == "MediaMarkt" or not d["imagen"]):
            d["imagen"] = r["imagen"]
    for slug, d in out.items():
        frescas = [t for t in d["ultimo"].values()
                   if (hoy - datetime.strptime(t["fecha"], "%Y-%m-%d").date()).days <= _VIG_FRESCO_DIAS]
        frescas.sort(key=lambda t: t["precio"])
        reacond = [t for t in frescas if " · " in (t["tienda"] or "")]
        frescas = [t for t in frescas if " · " not in (t["tienda"] or "")]
        serie = sorted(d["serie"].items())
        precios = [p for _f, p in serie]
        mejor = frescas[0] if frescas else None
        anteriores = precios[:-1]
        mediana = sorted(precios)[len(precios) // 2] if precios else 0
        en_minimo = bool(mejor and len(serie) >= _VIG_MIN_DIAS and anteriores
                         and mejor["precio"] <= min(anteriores) and mejor["precio"] <= mediana * 0.97)
        minimo = min(precios) if precios else 0
        d.update({
            "slug": slug, **_VIG_INFO[slug], "cat_label": _VIG_CATS.get(_VIG_INFO[slug]["cat"], ""),
            "tiendas": frescas, "reacond": reacond, "mejor": mejor, "serie": serie, "dias": len(serie),
            "desde": serie[0][0] if serie else None, "minimo": minimo,
            "minimo_fecha": next((f for f, p in serie if p == minimo), None),
            "maximo": max(precios) if precios else 0, "mediana": mediana, "en_minimo": en_minimo,
            "por_tienda": {t: sorted(v.items()) for t, v in d["por_tienda"].items()},
            "eans": eans.get(slug, []),
        })
    return out


@app.get("/api/vigilados")
def api_vigilados():
    datos = _vig_datos()
    lista = []
    for slug, *_ in _VIG_LISTA:
        d = datos.get(slug)
        if not d or not d["mejor"]:
            continue
        lista.append({
            "slug": slug, "nombre": d["nombre"], "categoria": d["cat"], "categoria_label": d["cat_label"],
            "precio": d["mejor"]["precio"], "tienda": d["mejor"]["tienda"], "imagen": d["imagen"],
            "imagen_mini": _vig_img(d["imagen"]),
            "n_tiendas": len(d["tiendas"]), "minimo": d["minimo"], "mediana": d["mediana"],
            "dias": d["dias"], "desde": d["desde"], "en_minimo": d["en_minimo"],
            "url": f"{_VIG_BASE}/{slug}",
        })
    return JSONResponse(content=lista, headers={"Cache-Control": "public, max-age=900"})


def _vig_img(u: str, grande: bool = False) -> str:
    """MediaMarkt sirve PNG de 1500×1500 (~350 KB): se piden reducidos a su CDN."""
    if not u:
        return ""
    return _re.sub(r"/fee_1500_1500_png$", "/fee_786_587_png" if grande else "/fee_325_225_png", u)


def _eur(p: float) -> str:
    s = f"{p:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s[:-3] + " €" if s.endswith(",00") else s + " €"


def _fecha_es(f: str) -> str:
    meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
             "septiembre", "octubre", "noviembre", "diciembre"]
    d = datetime.strptime(f, "%Y-%m-%d")
    return f"{d.day} de {meses[d.month - 1]} de {d.year}"


def _vig_grafica(serie: list) -> str:
    """SVG de la evolución del mejor precio de cada día (sin JS: lo lee cualquiera, Google incluido)."""
    if len(serie) < 2:
        return ""
    W, H, P = 640, 220, 30
    ps = [p for _f, p in serie]
    lo, hi = min(ps), max(ps)
    if hi - lo < 1:
        lo, hi = lo - 5, hi + 5
    def x(i): return P + i * (W - 2 * P) / (len(serie) - 1)
    def y(p): return H - P - (p - lo) * (H - 2 * P) / (hi - lo)
    pts = " ".join(f"{x(i):.1f},{y(p):.1f}" for i, (_f, p) in enumerate(serie))
    area = f"{x(0):.1f},{H - P} " + pts + f" {x(len(serie) - 1):.1f},{H - P}"
    imin = ps.index(min(ps))
    return (f'<svg class="graf" viewBox="0 0 {W} {H}" role="img" aria-label="Evolución del precio">'
            f'<line x1="{P}" y1="{y(hi):.1f}" x2="{W-P}" y2="{y(hi):.1f}" class="graf__guia"/>'
            f'<line x1="{P}" y1="{y(lo):.1f}" x2="{W-P}" y2="{y(lo):.1f}" class="graf__guia"/>'
            f'<text x="{W-P}" y="{y(hi)-8:.1f}" text-anchor="end" class="graf__txt">{_h(_eur(hi))}</text>'
            f'<text x="{W-P}" y="{y(lo)+18:.1f}" text-anchor="end" class="graf__txt">{_h(_eur(lo))}</text>'
            f'<polygon points="{area}" class="graf__area"/>'
            f'<polyline points="{pts}" class="graf__linea"/>'
            f'<circle cx="{x(imin):.1f}" cy="{y(ps[imin]):.1f}" r="6" class="graf__min"/>'
            f'<circle cx="{x(len(ps)-1):.1f}" cy="{y(ps[-1]):.1f}" r="6" class="graf__hoy"/></svg>'
            f'<p class="graf__pie"><span>{_h(_fecha_es(serie[0][0]))}</span>'
            f'<span><i class="graf__ley graf__ley--min"></i>Mínimo <i class="graf__ley graf__ley--hoy"></i>Hoy</span></p>')


# Logos de tienda (los mismos PNG que las tarjetas de oferta, /logos/, con los colores
# de cada marca). Tienda sin logo todavía: su nombre en texto.
_VIG_LOGOS = {"Amazon": ("amazon", 3.31), "MediaMarkt": ("mediamarkt", 7.45),
              "ElCorteIngles": ("elcorteingles", 1.78), "El Corte Inglés": ("elcorteingles", 1.78),
              "Decathlon": ("decathlon", 7.14), "Foot Locker": ("footlocker", 6.98),
              "Carrefour": ("carrefour", 1.53)}
# Un color fijo por tienda en la gráfica (el color sigue a la tienda, no a su puesto)
_VIG_COLORES = {"MediaMarkt": "#E0393E", "Amazon": "#F08A24", "Carrefour": "#257DE0",
                "PCBox": "#00A884", "TodoConsolas": "#6A4CE2", "El Corte Inglés": "#0A8A3A"}
_VIG_COLOR_RESTO = "#8A94A6"


def _vig_logo(tienda: str, alto: float = 18) -> str:
    l = _VIG_LOGOS.get(tienda)
    if not l:
        return f'<span class="tnombre">{_h(tienda)}</span>'
    h = min(alto, max(alto * 0.62, (alto * alto * 2.5 / l[1]) ** 0.5))
    return (f'<img class="tlogo" src="https://www.flipazo.es/logos/{l[0]}.png" alt="{_h(tienda)}" '
            f'width="{h * l[1]:.0f}" height="{h:.0f}" loading="lazy">')


def _fecha_corta(f: str) -> str:
    meses = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    d = datetime.strptime(f, "%Y-%m-%d")
    return f"{d.day} {meses[d.month - 1]}"


def _vig_grafica_tiendas(d: dict) -> str:
    """Una línea por tienda con su precio de cada día. SVG en el HTML (lo leen Google y
    los asistentes de IA sin ejecutar nada); el detalle al pasar el dedo es un extra.
    El eje nunca abarca menos de un 12 % del precio: con 1 € de diferencia, antes se
    dibujaba una montaña."""
    series = {t: v for t, v in d.get("por_tienda", {}).items() if v}
    fechas = sorted({f for v in series.values() for f, _ in v})
    if len(fechas) < 2:
        return ""
    W, H, L, R, T, B = 720, 260, 64, 18, 16, 34
    todos = [p for v in series.values() for _, p in v]
    lo, hi = min(todos), max(todos)
    centro = (lo + hi) / 2
    minimo_rango = max(centro * 0.12, 2)
    if hi - lo < minimo_rango:
        lo, hi = centro - minimo_rango / 2, centro + minimo_rango / 2
    margen = (hi - lo) * 0.08
    lo, hi = max(0, lo - margen), hi + margen
    idx = {f: i for i, f in enumerate(fechas)}
    def x(i): return L + i * (W - L - R) / (len(fechas) - 1)
    def y(v): return T + (hi - v) * (H - T - B) / (hi - lo)
    guias = ""
    for k in range(4):
        v = lo + (hi - lo) * k / 3
        guias += (f'<line x1="{L}" y1="{y(v):.1f}" x2="{W - R}" y2="{y(v):.1f}" class="g2__guia"/>'
                  f'<text x="{L - 8}" y="{y(v) + 4:.1f}" text-anchor="end" class="g2__eje">{_h(_eur(round(v)))}</text>')
    marcas = [0, len(fechas) // 2, len(fechas) - 1] if len(fechas) > 2 else [0, len(fechas) - 1]
    ejex = "".join(f'<text x="{x(i):.1f}" y="{H - 10}" text-anchor="{a}" class="g2__eje">{_h(_fecha_corta(fechas[i]))}</text>'
                   for i, a in zip(marcas, ["start", "middle", "end"] if len(marcas) == 3 else ["start", "end"]))
    lineas, ley, datos = "", "", {}
    orden = sorted(series, key=lambda t: series[t][-1][1])
    for t in orden:
        c = _VIG_COLORES.get(t, _VIG_COLOR_RESTO)
        pts = " ".join(f"{x(idx[f]):.1f},{y(p):.1f}" for f, p in series[t])
        ult_f, ult_p = series[t][-1]
        lineas += (f'<polyline points="{pts}" class="g2__linea" style="stroke:{c}"/>'
                   f'<circle cx="{x(idx[ult_f]):.1f}" cy="{y(ult_p):.1f}" r="4.5" style="fill:{c}"/>')
        ley += f'<li><i style="background:{c}"></i>{_vig_logo(t, 15)} <b>{_h(_eur(ult_p))}</b></li>'
        datos[t] = {"c": c, "p": {f: p for f, p in series[t]}}
    desc = "; ".join(f"{t}: hoy {_eur(series[t][-1][1])}" for t in orden)
    datos_js = json.dumps({"f": fechas, "s": datos, "L": L, "R": R, "W": W}, ensure_ascii=False).replace("</", "<\\/")
    return (f'<figure class="g2"><svg class="g2__svg" viewBox="0 0 {W} {H}" role="img" '
            f'aria-label="Precio de cada día por tienda desde el {_h(_fecha_es(fechas[0]))}. {_h(desc)}">'
            f'{guias}{ejex}{lineas}<line class="g2__cursor" x1="0" x2="0" y1="{T}" y2="{H - B}" style="display:none"/></svg>'
            f'<div class="g2__tip" hidden></div>'
            f'<figcaption><ul class="g2__ley">{ley}</ul></figcaption>'
            f'<script type="application/json" class="g2__datos">{datos_js}</script></figure>'
            + _VIG_GRAF_JS)


_VIG_GRAF_JS = """<script>(function(){var f=document.currentScript.previousElementSibling;if(!f)return;
var D=JSON.parse(f.querySelector('.g2__datos').textContent),svg=f.querySelector('svg'),cur=f.querySelector('.g2__cursor'),tip=f.querySelector('.g2__tip');
function eur(v){return v.toLocaleString('es-ES',{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2})+' \u20ac'}
function mover(e){var r=svg.getBoundingClientRect(),px=(e.clientX-r.left)*D.W/r.width,n=D.f.length,
i=Math.round((px-D.L)/((D.W-D.L-D.R)/(n-1)));i=Math.max(0,Math.min(n-1,i));var xx=D.L+i*(D.W-D.L-D.R)/(n-1),fe=D.f[i],h='<b>'+fe.split('-').reverse().join('/')+'</b>',filas=[];
for(var t in D.s){var p=D.s[t].p[fe];if(p!=null)filas.push([p,t,D.s[t].c])}filas.sort(function(a,b){return a[0]-b[0]});
filas.forEach(function(x){h+='<span><i style="background:'+x[2]+'"></i>'+x[1]+' '+eur(x[0])+'</span>'});
cur.setAttribute('x1',xx);cur.setAttribute('x2',xx);cur.style.display='';tip.innerHTML=h;tip.hidden=false;
var left=(xx/D.W)*r.width;tip.style.left=Math.min(Math.max(left-80,0),r.width-170)+'px'}
svg.addEventListener('pointermove',mover);svg.addEventListener('pointerdown',mover);
svg.addEventListener('pointerleave',function(){cur.style.display='none';tip.hidden=true})})();</script>"""


def _vig_preguntas(d: dict) -> list:
    """Preguntas y respuestas con datos de hoy: se enseñan en la página y van en FAQPage."""
    nombre, m, ts = d["nombre"], d["mejor"], d["tiendas"]
    hoy = _fecha_es(m["fecha"])
    otras = ", ".join(f"{t['tienda']} ({_eur(t['precio'])})" for t in ts[1:4])
    qa = [(f"¿Dónde está más barato el {nombre} hoy?",
           f"En {m['tienda']}, a {_eur(m['precio'])} ({hoy})."
           + (f" Le siguen {otras}." if otras else "")
           + f" Comparamos su precio cada día en {len(ts)} tienda{'s' if len(ts) != 1 else ''} de España.")]
    if d["dias"] >= 2:
        qa.append((f"¿Cuál es el precio más bajo que ha tenido el {nombre}?",
                   f"{_eur(d['minimo'])}, el {_fecha_es(d['minimo_fecha'])}. Lo vigilamos desde el "
                   f"{_fecha_es(d['desde'])} y en ese tiempo ha estado entre {_eur(d['minimo'])} y {_eur(d['maximo'])}."))
    if d["en_minimo"]:
        momento = (f"Sí: hoy está en el precio más bajo que le hemos visto en {d['dias']} días de seguimiento.")
    elif d["dias"] >= _VIG_MIN_DIAS and m["precio"] > d["minimo"]:
        momento = (f"Hoy cuesta {_eur(m['precio'] - d['minimo'])} más que su mínimo ({_eur(d['minimo'])}). "
                   f"Si no tienes prisa, puede volver a bajar.")
    else:
        momento = (f"Llevamos {d['dias']} días siguiéndolo: todavía no tenemos historial suficiente para "
                   f"decir si este precio es bajo para él.")
    qa.append((f"¿Es buen momento para comprar el {nombre}?", momento))
    qa.append(("¿Cómo sabéis el precio de cada tienda?",
               "Lo leemos cada día del catálogo que cada tienda publica para sus afiliados (o de su web), "
               "contamos el color o la versión más barata del mismo modelo y guardamos el precio de cada día. "
               "Los reacondicionados y de segunda mano van aparte."))
    return qa
# Mismo sistema que index.html y cupones.html (design_guidelines): Nunito para la UI,
# Playfair Display en el nombre del producto, rojo de marca en CTA, precio en azul
# #0581FC (#4FA8FF en oscuro), turquesa para el sello positivo, mismo header/footer
# y modo oscuro con data-theme + localStorage "flipazo_theme".
_VIG_CSS = """
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
:root {
  --brand: #F52834; --brand-hover: #D41F2A; --ink: #111827; --ink-light: #4B5563; --bg: #FEFEF8;
  --surface: #F3F4F6; --card-bg: #FFFFFF; --border: #E5E7EB; --text-mid: #6B7280; --text-dim: #9CA3AF;
  --text-faint: #9CA3AF; --teal: #14C1AE; --teal-ink: #0D7A6F; --teal-light: #E6F9F7; --price: #0581FC;
  --sans: 'Nunito', system-ui, sans-serif; --serif: 'Playfair Display', Georgia, serif;
  --card-shadow: 0 1px 3px rgba(0,0,0,0.04), 0 4px 16px rgba(0,0,0,0.06);
  --card-shadow-hover: 0 8px 24px rgba(0,0,0,0.10), 0 2px 6px rgba(0,0,0,0.05);
}
[data-theme="dark"] {
  color-scheme: dark;
  --ink: #F9FAFB; --ink-light: #D1D5DB; --bg: #111827; --surface: #1F2937; --card-bg: #1F2937;
  --border: #374151; --text-mid: #9CA3AF; --text-dim: #6B7280; --text-faint: #6B7280;
  --teal-ink: #5EEAD4; --teal-light: #0D2420; --price: #4FA8FF; --card-shadow: none; --card-shadow-hover: none;
}
html { scroll-behavior: smooth; }
body { background: var(--bg); color: var(--ink); font-family: var(--sans); -webkit-font-smoothing: antialiased; }
a { color: var(--brand); text-decoration: none; }
a:hover { text-decoration: underline; }

.site-header { position: sticky; top: 0; z-index: 100; background: var(--bg); border-bottom: 1px solid var(--border); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); }
[data-theme="dark"] .site-header { background: #111827; border-color: #1F2937; }
.site-header__inner { display: flex; align-items: center; justify-content: space-between; padding: 0 40px; height: 64px; gap: 24px; }
.site-logo { flex-shrink: 0; display: flex; align-items: center; }
.site-logo__img { display: block; height: 49px; width: auto; mix-blend-mode: multiply; }
[data-theme="dark"] .site-logo__img { mix-blend-mode: screen; }
.header-nav { display: flex; align-items: center; gap: 18px; flex-shrink: 0; }
.header-nav__link { font-size: 13px; font-weight: 600; color: var(--text-mid); white-space: nowrap; }
.header-nav__link:hover { color: var(--ink); text-decoration: none; }
.header-nav__link--active { color: var(--brand); }
.theme-toggle { background: none; border: none; cursor: pointer; font-size: 15px; color: var(--text-mid); padding: 6px; border-radius: 8px; line-height: 1; }
.theme-toggle:hover { color: var(--ink); background: var(--surface); }

.page-hero { padding: 48px 40px 32px; max-width: 900px; margin: 0 auto; text-align: center; }
.page-hero__eyebrow { font-size: 10px; font-weight: 800; letter-spacing: 0.22em; text-transform: uppercase; color: var(--brand); margin-bottom: 14px; }
.page-hero__title { font-weight: 800; font-size: clamp(22px, 2.8vw, 30px); line-height: 1.25; margin-bottom: 14px; }
.page-hero__subtitle { font-size: 15.5px; font-weight: 500; color: var(--ink-light); line-height: 1.7; max-width: 580px; margin: 0 auto; }

.content { max-width: 1040px; margin: 0 auto; padding: 8px 40px 72px; }
.content--ficha { max-width: 920px; }
.migas { font-size: 12px; font-weight: 700; color: var(--text-dim); margin: 24px 0 16px; }
.migas a { color: var(--text-mid); }
.sec-title { font-size: 18px; font-weight: 800; margin: 40px 0 14px; }
.sec-note { font-size: 14px; font-weight: 500; color: var(--ink-light); line-height: 1.7; }

/* ── Chips de categoría (índice) ── */
.chips { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; margin: 0 auto 8px; max-width: 900px; }
.chip { font-size: 13px; font-weight: 700; color: var(--ink-light); background: var(--surface); border: 1.5px solid var(--border); border-radius: 9999px; padding: 7px 14px; }
.chip:hover { border-color: var(--teal); text-decoration: none; }
.chip b { font-weight: 800; color: var(--text-dim); font-size: 11px; margin-left: 2px; }

/* ── Tarjeta de producto (como .deal del listado) ── */
.grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 22px; }
.card { display: flex; flex-direction: column; background: var(--card-bg); border: 1px solid var(--border); border-radius: 16px; box-shadow: var(--card-shadow); overflow: hidden; transition: box-shadow .2s, transform .2s; color: inherit; }
.card:hover { box-shadow: var(--card-shadow-hover); transform: translateY(-2px); text-decoration: none; }
.card__img { position: relative; aspect-ratio: 1; background: #fff; display: flex; align-items: center; justify-content: center; padding: 14px; }
.card__img img { max-width: 100%; max-height: 100%; object-fit: contain; }
.card__min { position: absolute; top: 10px; left: 10px; font-size: 10.5px; font-weight: 800; color: #fff; background: var(--teal); padding: 4px 9px; border-radius: 9999px; }
.card__store { font-size: 10px; font-weight: 800; letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-faint); padding: 12px 16px 0; }
.card__title { font-family: var(--serif); font-weight: 700; font-size: 15px; line-height: 1.3; color: var(--ink); padding: 4px 16px 0; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.6em; }
.card__price { font-weight: 900; font-size: 24px; color: var(--price); padding: 8px 16px 16px; line-height: 1; }
.card__price small { font-size: 11px; font-weight: 700; color: var(--text-mid); margin-left: 4px; }

/* ── Ficha ── */
.ficha { display: grid; grid-template-columns: 340px 1fr; gap: 32px; align-items: center; background: var(--card-bg); border: 1px solid var(--border); border-radius: 16px; box-shadow: var(--card-shadow); padding: 24px; }
.ficha__img { aspect-ratio: 1; background: #fff; border-radius: 12px; display: flex; align-items: center; justify-content: center; padding: 18px; }
.ficha__img img { max-width: 100%; max-height: 100%; object-fit: contain; }
.ficha__store { font-size: 10px; font-weight: 800; letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-faint); }
.ficha__title { font-family: var(--serif); font-weight: 700; font-size: clamp(24px, 3vw, 32px); line-height: 1.2; margin: 6px 0 18px; }
.ficha__label { font-size: 10px; font-weight: 800; letter-spacing: .04em; text-transform: uppercase; color: var(--price); }
.ficha__price { font-weight: 900; font-size: 44px; color: var(--price); line-height: 1.05; margin-top: 2px; }
.ficha__donde { font-size: 13px; font-weight: 600; color: var(--text-mid); margin: 6px 0 14px; }
.sello { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 700; padding: 5px 12px; border-radius: 9999px; color: var(--teal-ink); background: var(--teal-light); }
.sello--neutro { color: var(--ink-light); background: var(--surface); }
[data-theme="dark"] .sello--neutro { background: #374151; }
.cta { display: inline-flex; align-items: center; justify-content: center; gap: 8px; margin-top: 18px; background: var(--brand); color: #fff; font-size: 15px; font-weight: 800; padding: 13px 26px; border-radius: 12px; transition: background .15s; }
.cta:hover { background: var(--brand-hover); text-decoration: none; }

.tiendas { display: flex; flex-direction: column; gap: 10px; }
.tienda { display: flex; align-items: center; gap: 14px; background: var(--card-bg); border: 1px solid var(--border); border-radius: 14px; padding: 14px 18px; box-shadow: var(--card-shadow); }
.tienda__name { flex: 1; font-weight: 800; font-size: 15px; }
.tienda__best { font-size: 10px; font-weight: 800; color: var(--teal-ink); background: var(--teal-light); padding: 3px 8px; border-radius: 9999px; margin-left: 8px; vertical-align: middle; }
.tienda__price { font-weight: 900; font-size: 20px; color: var(--price); white-space: nowrap; }
.tienda__go { font-size: 13px; font-weight: 800; color: var(--brand); border: 1.5px solid var(--brand); padding: 7px 14px; border-radius: 9999px; white-space: nowrap; }
.tienda__go:hover { background: var(--brand); color: #fff; text-decoration: none; }
.tlogo { display: inline-block; vertical-align: middle; object-fit: contain; }
.tnombre { font-weight: 800; }
.tienda__name { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; }
.tienda__name .tienda__best { margin-left: 0; }
.tienda__visto { font-size: 11px; font-weight: 600; color: var(--text-mid); }
.tienda__dif { font-size: 12px; font-weight: 700; color: var(--text-mid); white-space: nowrap; }
.ficha__donde { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
.resumen { margin: 22px 0 0; font-size: 16px; line-height: 1.6; color: var(--ink-light); max-width: 46em; }
.resumen b { color: var(--ink); }
.faqs { display: flex; flex-direction: column; gap: 8px; }
.faq { background: var(--card-bg); border: 1px solid var(--border); border-radius: 12px; padding: 12px 16px; }
.faq summary { cursor: pointer; font-weight: 800; font-size: 15px; }
.faq p { margin-top: 8px; font-size: 15px; line-height: 1.6; color: var(--ink-light); }
.g2 { position: relative; margin: 0; background: var(--card-bg); border: 1px solid var(--border); border-radius: 14px; padding: 12px 10px 6px; }
.g2__svg { display: block; width: 100%; height: auto; touch-action: pan-y; }
.g2__guia { stroke: var(--border); stroke-dasharray: 3 5; }
.g2__eje { fill: var(--text-mid); font: 600 11px var(--sans); }
.g2__linea { fill: none; stroke-width: 2.5; stroke-linejoin: round; stroke-linecap: round; }
.g2__cursor { stroke: var(--text-mid); stroke-width: 1; stroke-dasharray: 3 3; }
.g2__tip { position: absolute; top: 8px; min-width: 150px; background: var(--ink); color: var(--bg); border-radius: 8px; padding: 8px 10px; font-size: 12px; line-height: 1.6; pointer-events: none; }
.g2__tip span { display: block; }
.g2__tip i, .g2__ley i { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
.g2__ley { list-style: none; display: flex; flex-wrap: wrap; gap: 8px 18px; padding: 6px 8px 4px; font-size: 13px; }
.g2__ley li { display: flex; align-items: center; gap: 6px; }

.datos { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 14px; }
.dato { background: var(--surface); border-radius: 14px; padding: 16px; }
.dato b { display: block; font-size: 22px; font-weight: 900; }
.dato span { font-size: 12px; font-weight: 700; color: var(--text-mid); }
.dato--min b { color: var(--teal-ink); }
.graf { display: block; width: 100%; height: auto; background: var(--card-bg); border: 1px solid var(--border); border-radius: 14px; }
.graf__linea { fill: none; stroke: var(--price); stroke-width: 3; stroke-linejoin: round; stroke-linecap: round; }
.graf__area { fill: var(--price); opacity: .08; }
.graf__guia { stroke: var(--border); stroke-dasharray: 4 5; }
.graf__txt { fill: var(--text-mid); font: 700 12px var(--sans); }
.graf__min { fill: var(--teal); }
.graf__hoy { fill: var(--brand); }
.graf__pie { display: flex; justify-content: space-between; font-size: 12px; font-weight: 600; color: var(--text-mid); margin: 8px 2px 0; }
.graf__ley { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin: 0 5px 0 12px; vertical-align: middle; }
.graf__ley--min { background: var(--teal); }
.graf__ley--hoy { background: var(--brand); }
.aviso { background: var(--surface); border-radius: 14px; padding: 16px 18px; font-size: 14px; font-weight: 500; color: var(--ink-light); line-height: 1.6; }

.footer { border-top: 1.5px solid var(--border); padding: 20px 40px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }
[data-theme="dark"] .footer { border-color: #374151; }
.footer__links { display: flex; gap: 22px; flex-wrap: wrap; }
.footer__links a { font-size: 11px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; color: var(--text-mid); }
.footer__links a:hover { color: var(--brand); text-decoration: none; }
@media (max-width: 767px) { .header-nav__link--escritorio { display: none !important; } }
.footer__copy { font-size: 11px; color: var(--text-dim); }
.legal { font-size: 12px; color: var(--text-dim); text-align: center; margin-top: 40px; }

@media (max-width: 900px) {
  .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .ficha { grid-template-columns: 1fr; }
  .ficha__img { max-width: 320px; margin: 0 auto; }
}
@media (max-width: 640px) {
  .site-header__inner { padding: 0 16px; gap: 12px; }
  .header-nav { gap: 12px; }
  .page-hero { padding: 32px 16px 20px; }
  .content, .footer { padding-left: 16px; padding-right: 16px; }
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .card__store { padding: 10px 12px 0; }
  .card__title { font-size: 14px; padding: 4px 12px 0; }
  .card__price { font-size: 20px; padding: 6px 12px 12px; }
  .ficha { padding: 16px; gap: 18px; }
  .ficha__price { font-size: 38px; }
  .cta { width: 100%; }
  .tienda { flex-wrap: wrap; padding: 12px 14px; gap: 8px 12px; }
  .tienda__name { flex-basis: 100%; }
  .tienda__price { flex: 1; }
  .datos { gap: 8px; }
  .dato { padding: 12px; }
  .dato b { font-size: 17px; }
  .chips { flex-wrap: nowrap; overflow-x: auto; justify-content: flex-start; margin: 0 -16px 8px; padding: 0 16px 2px; scrollbar-width: none; }
  .chips::-webkit-scrollbar { display: none; }
  .chip { flex-shrink: 0; }
}
"""

_VIG_TEMA_JS = ("<script>(function(){ var t = localStorage.getItem('flipazo_theme')||'light'; "
                "if(t==='dark') document.documentElement.setAttribute('data-theme','dark'); })();</script>"
                "<script>(function(){ var s = localStorage.getItem('flipazo_consent'); if (!s) return;"
                " try { if (!JSON.parse(s).analytics) return; } catch(e){ return; }"
                " var el = document.createElement('script'); el.async = true;"
                " el.src = 'https://www.googletagmanager.com/gtag/js?id=G-KF6VN7G349'; document.head.appendChild(el);"
                " window.dataLayer = window.dataLayer || []; window.gtag = function(){ dataLayer.push(arguments); };"
                " gtag('js', new Date()); gtag('config', 'G-KF6VN7G349', { anonymize_ip: true }); })();</script>")


def _vig_pagina(titulo: str, descripcion: str, canonical: str, cuerpo: str, jsonld: str = "",
                imagen: str = "") -> HTMLResponse:
    og_img = imagen or "https://www.flipazo.es/og-image.png"
    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{_h(titulo)}</title>
  <meta name="description" content="{_h(descripcion)}" />
  <link rel="canonical" href="{canonical}" />
  <meta property="og:title" content="{_h(titulo)}" />
  <meta property="og:description" content="{_h(descripcion)}" />
  <meta property="og:url" content="{canonical}" />
  <meta property="og:type" content="website" />
  <meta property="og:image" content="{_h(og_img)}" />
  <meta property="og:locale" content="es_ES" />
  <meta property="og:site_name" content="Flipazo" />
  <meta name="twitter:card" content="summary_large_image" />
  <link rel="icon" type="image/png" sizes="512x512" href="https://www.flipazo.es/favicon.png">
  <link rel="apple-touch-icon" href="https://www.flipazo.es/favicon.png">
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@700;900&family=Nunito:wght@400;500;600;700;800;900&display=swap" rel="stylesheet" />
  <style>{_VIG_CSS}</style>
  {_VIG_TEMA_JS}
  {jsonld}
  <script src="https://www.flipazo.es/fz-metricas.js" defer></script>
</head>
<body>
  <header class="site-header">
    <div class="site-header__inner">
      <a href="https://www.flipazo.es/" class="site-logo" title="Flipazo — inicio">
        <img src="https://www.flipazo.es/flipazo-logo.png" alt="Flipazo" height="49" class="site-logo__img">
      </a>
      <nav class="header-nav" aria-label="Navegación principal">
        <a href="https://www.flipazo.es/" class="header-nav__link">Ofertas</a>
        <a href="{_VIG_BASE}" class="header-nav__link header-nav__link--active">Precios</a>
        <a href="https://www.flipazo.es/cupones" class="header-nav__link">Cupones</a>
        <a href="https://www.flipazo.es/historia" class="header-nav__link header-nav__link--escritorio">Historias</a>
        <a href="https://www.flipazo.es/blog" class="header-nav__link">Blog</a>
        <button class="theme-toggle" onclick="(function(){{var t=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';document.documentElement.setAttribute('data-theme',t);localStorage.setItem('flipazo_theme',t);this.textContent=t==='dark'?'☀':'☾';}}).call(this)" aria-label="Cambiar tema">☾</button>
      </nav>
    </div>
  </header>
{cuerpo}
  <footer class="footer">
    <nav class="footer__links" aria-label="Legal">
      <a href="https://www.flipazo.es/">Ofertas</a>
      <a href="{_VIG_BASE}">Precios</a>
      <a href="https://www.flipazo.es/cupones">Cupones</a>
      <a href="https://www.flipazo.es/blog">Blog</a>
      <a href="https://www.flipazo.es/faq">FAQ</a>
      <a href="https://www.flipazo.es/sobre">Sobre</a>
      <a href="https://www.flipazo.es/historia">Historias</a>
      <a href="https://www.flipazo.es/privacidad">Privacidad</a>
      <a href="mailto:hola@flipazo.es">Contacto</a>
    </nav>
    <span class="footer__copy">© 2026 Flipazo · Barcelona, España</span>
  </footer>
  <script>if (document.documentElement.getAttribute('data-theme') === 'dark') document.querySelector('.theme-toggle').textContent = '☀';</script>
</body>
</html>"""
    return HTMLResponse(html, headers={"Cache-Control": "public, max-age=1800"})


def _vig_tarjeta(x: dict) -> str:
    m = x["mejor"]
    tienda = (f"Más barato en {m['tienda']}" if len(x["tiendas"]) > 1 else m["tienda"])
    sello = '<span class="card__min">En su mínimo</span>' if x["en_minimo"] else ""
    return (f'<a class="card" href="{_VIG_BASE}/{x["slug"]}">'
            f'<div class="card__img">{sello}<img src="{_h(_vig_img(x["imagen"]))}" alt="{_h(x["nombre"])}" loading="lazy"></div>'
            f'<span class="card__store">{_h(tienda)}</span>'
            f'<span class="card__title">{_h(x["nombre"])}</span>'
            f'<span class="card__price">{_h(_eur(m["precio"]))}</span></a>')


@app.get("/precio/{slug}")
def pagina_precio(slug: str):
    datos = _vig_datos()
    d = datos.get(slug)
    if slug not in _VIG_INFO or not d or not d["mejor"]:
        cuerpo = ('<div class="page-hero"><p class="page-hero__eyebrow">Precios vigilados</p>'
                  '<h1 class="page-hero__title">Este producto no está en la lista</h1>'
                  f'<p class="page-hero__subtitle"><a href="{_VIG_BASE}">Ver todos los precios vigilados</a></p></div>')
        r = _vig_pagina("Producto no encontrado | Flipazo", "Producto no encontrado.", _VIG_BASE, cuerpo)
        r.status_code = 404
        return r
    m, nombre = d["mejor"], d["nombre"]
    canonical = f"{_VIG_BASE}/{slug}"
    if d["en_minimo"]:
        sello = f'<span class="sello">📉 En su precio mínimo · lo vigilamos hace {d["dias"]} días</span>'
    elif d["dias"] >= _VIG_MIN_DIAS and m["precio"] > d["minimo"]:
        sello = f'<span class="sello sello--neutro">Lo hemos visto a {_h(_eur(d["minimo"]))}</span>'
    else:
        sello = f'<span class="sello sello--neutro">Lo vigilamos desde el {_h(_fecha_es(d["desde"]))}</span>'
    hoy_iso = datetime.now(timezone.utc).date().isoformat()
    def _visto(f):
        return "" if f >= (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat() else \
            f'<span class="tienda__visto">visto el {_h(_fecha_corta(f))}</span>'
    filas = "".join(
        f'<div class="tienda"><span class="tienda__name">{_vig_logo(t["tienda"])}'
        f'{"<span class=tienda__best>Más barato</span>" if i == 0 and len(d["tiendas"]) > 1 else ""}'
        f'{_visto(t["fecha"])}</span>'
        f'{f"""<span class="tienda__dif">+{_h(_eur(t["precio"] - m["precio"]))}</span>""" if i and t["precio"] > m["precio"] else ""}'
        f'<span class="tienda__price">{_h(_eur(t["precio"]))}</span>'
        f'<a class="tienda__go" href="/r/p/{slug}?t={urllib.parse.quote(t["tienda"])}&amp;lugar=precio.tiendas" rel="sponsored nofollow noopener" target="_blank">Ir a la tienda</a></div>'
        for i, t in enumerate(d["tiendas"]))
    filas_reacond = "".join(
        f'<div class="tienda"><span class="tienda__name">{_h(t["tienda"].split(" · ")[0])}'
        f'<span class="tienda__best" style="background:var(--surface);color:var(--ink-light)">{_h(t["tienda"].split(" · ")[1])}</span></span>'
        f'<span class="tienda__price">{_h(_eur(t["precio"]))}</span>'
        f'<a class="tienda__go" href="/r/p/{slug}?t={urllib.parse.quote(t["tienda"])}&amp;lugar=precio.reacondicionados" rel="sponsored nofollow noopener" target="_blank">Ir a la tienda</a></div>'
        for t in d.get("reacond", []))
    datos_html = (f'<div class="datos"><div class="dato"><b>{_h(_eur(m["precio"]))}</b><span>Mejor precio hoy</span></div>'
                  f'<div class="dato dato--min"><b>{_h(_eur(d["minimo"]))}</b><span>Mínimo visto</span></div>'
                  f'<div class="dato"><b>{_h(_eur(d["maximo"]))}</b><span>Máximo visto</span></div></div>')
    graf = _vig_grafica_tiendas(d) or _vig_grafica(d["serie"]) or (
        f'<p class="aviso">Empezamos a vigilarlo el {_h(_fecha_es(d["desde"]))}. La gráfica aparece en cuanto '
        f'tengamos más de un día de precios, y no diremos que está en su mínimo hasta llevar '
        f'{_VIG_MIN_DIAS} días mirándolo.</p>')
    rel = [x for s, x in datos.items() if s != slug and x["cat"] == d["cat"] and x["mejor"]][:4]
    tiendas_txt = ", ".join(sorted({t["tienda"] for t in d["tiendas"]}))
    preguntas = _vig_preguntas(d)
    manana = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    producto = {
        "@context": "https://schema.org", "@type": "Product", "name": nombre, "image": d["imagen"] or None,
        "url": canonical, "category": d["cat_label"], "brand": {"@type": "Brand", "name": nombre.split()[0]},
        "offers": {"@type": "AggregateOffer", "priceCurrency": "EUR", "lowPrice": round(m["precio"], 2),
                   "highPrice": round(d["tiendas"][-1]["precio"], 2), "offerCount": len(d["tiendas"]),
                   "offers": [{"@type": "Offer", "price": round(t["precio"], 2), "priceCurrency": "EUR",
                               "availability": "https://schema.org/InStock", "priceValidUntil": manana,
                               "url": f"https://www.flipazo.es/r/p/{slug}?t={urllib.parse.quote(t['tienda'])}",
                               "seller": {"@type": "Organization", "name": t["tienda"]}} for t in d["tiendas"]]},
    }
    if d.get("eans"):
        producto["gtin13"] = d["eans"][0].zfill(13)
    jsonld = (json.dumps(producto, ensure_ascii=False) + '</script><script type="application/ld+json">'
              + json.dumps({"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
                  {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
                  for q, a in preguntas]}, ensure_ascii=False)
              + '</script><script type="application/ld+json">'
              + json.dumps({"@context": "https://schema.org", "@type": "WebPage", "url": canonical,
                            "dateModified": m["fecha"], "inLanguage": "es-ES"}, ensure_ascii=False))
    otras_txt = ", ".join(f"{t['tienda']} ({_eur(t['precio'])})" for t in d["tiendas"][1:])
    resumen = (f'<p class="resumen">A {_h(_fecha_es(m["fecha"]))}, el precio más bajo del {_h(nombre)} es '
               f'<b>{_h(_eur(m["precio"]))} en {_h(m["tienda"])}</b>'
               + (f'. También lo comparamos en {_h(otras_txt)}' if otras_txt else "")
               + (f'. Desde el {_h(_fecha_es(d["desde"]))} ha costado entre {_h(_eur(d["minimo"]))} y {_h(_eur(d["maximo"]))}.'
                  if d["dias"] >= 2 else ".") + '</p>')
    faq_html = "".join(f'<details class="faq"><summary>{_h(q)}</summary><p>{_h(a)}</p></details>' for q, a in preguntas)
    cuerpo = f"""
  <main class="content content--ficha">
    <p class="migas"><a href="{_VIG_BASE}">Precios vigilados</a> · <a href="{_VIG_BASE}#{d["cat"]}">{_h(d["cat_label"])}</a></p>
    <section class="ficha">
      <div class="ficha__img">{f'<img src="{_h(_vig_img(d["imagen"], True))}" alt="{_h(nombre)}">' if d["imagen"] else ""}</div>
      <div>
        <span class="ficha__store">{_h(d["cat_label"])}</span>
        <h1 class="ficha__title">{_h(nombre)}</h1>
        <span class="ficha__label">Mejor precio hoy</span>
        <div class="ficha__price">{_h(_eur(m["precio"]))}</div>
        <p class="ficha__donde">en {_vig_logo(m["tienda"], 16)} <span>actualizado el {_h(_fecha_es(m["fecha"]))}</span></p>
        {sello}<br>
        <a class="cta" href="/r/p/{slug}?t={urllib.parse.quote(m["tienda"])}&amp;lugar=precio.cta" rel="sponsored nofollow noopener" target="_blank">Ver en {_h(m["tienda"])}</a>
      </div>
    </section>
    {resumen}

    <h2 class="sec-title">Precio en cada tienda</h2>
    <div class="tiendas">{filas}</div>

    {f'<h2 class="sec-title">Reacondicionado o de segunda mano</h2><div class="tiendas">{filas_reacond}</div><p class="legal" style="margin-top:10px;text-align:left">No es el mismo producto que el nuevo: no cuenta para el mejor precio ni para la gráfica.</p>' if filas_reacond else ""}

    <h2 class="sec-title">Cómo ha cambiado el precio</h2>
    {datos_html}
    {graf}

    <h2 class="sec-title">Preguntas frecuentes</h2>
    <div class="faqs">{faq_html}</div>

    <h2 class="sec-title">Cómo lo calculamos</h2>
    <p class="sec-note">Cada día miramos el precio de este modelo en {_h(tiendas_txt)}; si hay varios colores, contamos el más barato. «En su precio mínimo» solo aparece cuando llevamos al menos {_VIG_MIN_DIAS} días vigilándolo y el de hoy es el precio más bajo que le hemos visto. No es uno de nuestros chollos (esos exigen un −40% real): sirve para saber si es buen momento de comprar algo que ya ibas a comprar.</p>
    {f'<h2 class="sec-title">Más en {_h(d["cat_label"].lower())}</h2><div class="grid">{"".join(_vig_tarjeta(x) for x in rel)}</div>' if rel else ""}
    <p class="legal">Algunos enlaces son de afiliado: si compras, la tienda nos paga una comisión y a ti no te cuesta más.</p>
  </main>"""
    titulo = f"{nombre}: dónde es más barato hoy ({_eur(m['precio'])} en {m['tienda']}) | Flipazo"
    desc = (f"Hoy el {nombre} cuesta {_eur(m['precio'])} en {m['tienda']}, el precio más bajo de las "
            f"{len(d['tiendas'])} tiendas que comparamos. Gráfica del precio de cada día en cada tienda "
            f"desde el {_fecha_es(d['desde'])}.")
    return _vig_pagina(titulo, desc, canonical, cuerpo, f'<script type="application/ld+json">{jsonld}</script>',
                       _vig_img(d["imagen"], True))


@app.get("/precio")
def indice_precios():
    datos = _vig_datos()
    chips, bloques = [], []
    for cat, label in _VIG_CATS.items():
        items = [datos[s] for s, *_ in _VIG_LISTA if s in datos and datos[s]["cat"] == cat and datos[s]["mejor"]]
        if not items:
            continue
        chips.append(f'<a class="chip" href="#{cat}">{_h(label)} <b>{len(items)}</b></a>')
        bloques.append(f'<h2 class="sec-title" id="{cat}">{_h(label)}</h2>'
                       f'<div class="grid">{"".join(_vig_tarjeta(x) for x in items)}</div>')
    n = sum(1 for x in datos.values() if x["mejor"])
    cuerpo = f"""
  <div class="page-hero">
    <p class="page-hero__eyebrow">📉 Precios vigilados · España</p>
    <h1 class="page-hero__title">Lo que más se compra, con su precio de hoy</h1>
    <p class="page-hero__subtitle">{n} productos muy vendidos cuyo precio miramos cada día en varias tiendas. Entra en cualquiera para ver dónde está más barato y cómo ha cambiado.</p>
  </div>
  <main class="content">
    <nav class="chips" aria-label="Categorías">{"".join(chips)}</nav>
    {"".join(bloques)}
    <p class="legal">Algunos enlaces son de afiliado: si compras, la tienda nos paga una comisión y a ti no te cuesta más.</p>
  </main>"""
    lista_ld = json.dumps({
        "@context": "https://schema.org", "@type": "ItemList", "name": "Precios vigilados en Flipazo",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "url": f"{_VIG_BASE}/{x['slug']}",
             "name": f"{x['nombre']}: {_eur(x['mejor']['precio'])} en {x['mejor']['tienda']}"}
            for i, x in enumerate(datos[s] for s, *_ in _VIG_LISTA if s in datos and datos[s]["mejor"])]},
        ensure_ascii=False)
    return _vig_pagina("Precios vigilados: dónde es más barato hoy (móviles, tablets, consolas…) | Flipazo",
                       f"Precio de hoy de {n} productos muy vendidos en MediaMarkt, Carrefour, Amazon y otras "
                       f"tiendas de España, con la gráfica de cada día y la tienda más barata.",
                       _VIG_BASE, cuerpo, f'<script type="application/ld+json">{lista_ld}</script>')


@app.get("/sitemap-precios.xml")
def sitemap_precios():
    datos = _vig_datos()
    urls = [(_VIG_BASE, datetime.now(timezone.utc).strftime("%Y-%m-%d"))] + [
        (f"{_VIG_BASE}/{s}", d["mejor"]["fecha"]) for s, d in datos.items() if d["mejor"]]
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "".join(f"  <url><loc>{u}</loc><lastmod>{f}</lastmod></url>\n" for u, f in urls) + "</urlset>\n")
    return Response(xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})


# ══════════════════════════════════════════════════════════════════════════════
# "¿QUÉ REGALAR?" — asistente de regalos con IA (2-dic-2026)
# Un cuestionario corto en la web (ocasión, para quién, edad, gustos, presupuesto…)
# → aquí se preseleccionan, SIN IA, hasta 120 ofertas vivas que encajan (presupuesto,
# gustos, edad, variedad de tiendas) → Claude elige 6-8 y explica en una frase por qué
# encajan. La IA SOLO puede elegir de esa lista (ids cortos c1…cN que se validan), así
# que no inventa productos ni precios. Sin IA (error o cupo agotado) se devuelve la
# preselección ordenada, sin frases.
# ══════════════════════════════════════════════════════════════════════════════
_REGALO_MODELOS = [m for m in (os.getenv("REGALO_MODEL", "claude-haiku-5-5"), _FICHA_MODEL) if m]
_REGALO_CAP_DIARIO = int(os.getenv("REGALO_IA_CAP_DIARIO", "600"))
_REGALO_CAP_IP = int(os.getenv("REGALO_IA_CAP_IP", "25"))
_regalo_lock = threading.Lock()
_regalo_cont = {"fecha": "", "n": 0, "ip": {}}
_regalo_cache: dict = {}            # clave → (timestamp, respuesta)
_REGALO_CACHE_S = 2 * 3600

_REGALO_OCASIONES = {
    "cumpleanos": "cumpleaños", "navidad": "Navidad", "reyes": "Reyes", "boda": "boda",
    "aniversario": "aniversario", "sanvalentin": "San Valentín", "padre": "Día del Padre",
    "madre": "Día de la Madre", "nacimiento": "nacimiento / baby shower", "bautizo": "bautizo",
    "comunion": "comunión", "graduacion": "graduación", "casa": "casa nueva",
    "amigoinvisible": "amigo invisible", "jubilacion": "jubilación o despedida",
    "gracias": "para dar las gracias", "porquesi": "porque sí",
}
_REGALO_PARA = {
    "pareja": "su pareja", "madre": "su madre", "padre": "su padre", "hijo": "su hijo o hija",
    "hermano": "su hermano o hermana", "abuelo": "su abuelo o abuela", "amigo": "un amigo o amiga",
    "companero": "un compañero de trabajo", "jefe": "su jefe o jefa", "bebe": "un bebé",
    "sobrino": "su sobrino o sobrina", "profe": "un profesor o profesora", "yo": "sí mismo (autorregalo)",
}
_REGALO_EDADES = {"0-2": (0, 2), "3-5": (3, 5), "6-9": (6, 9), "10-13": (10, 13), "14-17": (14, 17),
                  "18-25": (18, 25), "26-40": (26, 40), "41-60": (41, 60), "60+": (60, 99)}
_REGALO_PRESUPUESTO = {"20": (0, 20), "50": (20, 50), "100": (50, 100), "200": (100, 200),
                       "200+": (200, 3000), "libre": (0, 3000)}
# Gustos → cómo reconocerlos en una oferta (título, en minúsculas) y/o su categoría
_REGALO_GUSTOS = {
    "tecnologia": (r"port[aá]til|tablet|ipad|m[oó]vil|smartphone|smartwatch|auricular|altavoz|kindle|monitor|televisor|\btv\b|c[aá]mara", {"tecnologia"}),
    # «mando» sin el de la tele: «Mando TV One For All» encajaba con videojuegos
    "videojuegos": (r"nintendo|switch|\bps[45]\b|playstation|xbox|videojuego|consola|gaming|"
                    r"\bmando\b(?![^,]{0,15}\b(?:tv|televisi[oó]n|a distancia|universal)\b)", set()),
    "deporte": (r"deport|f[uú]tbol|bal[oó]n|raqueta|zapatilla", {"deportes"}),
    "running": (r"running|\btrail\b|garmin|forerunner|puls[oó]metro|correr|polar\b|suunto|coros\b|reloj[^,]{0,30}\bgps\b", set()),
    "padel": (r"p[aá]del|\bpala\b", set()),
    "montana": (r"monta[ñn]|trekking|senderismo|forro polar|plum[ií]fero|gore-?tex|softshell|esqu[ií]", set()),
    "ciclismo": (r"\bbici|ciclismo|maillot|culotte|\bcasco\b", set()),   # \b: "Cascos Bluetooth" son auriculares
    "fitness": (r"fitness|mancuerna|kettlebell|esterilla|yoga|pesas|gimnasio", set()),
    "cocina": (r"freidora|batidora|robot de cocina|sart[eé]n|\bollas?\b|horno|microondas|kitchenaid|tostadora|hervidor|\bcuchillos?\b|cocina|amasadora|heladera|creami", set()),
    "cafe": (r"cafetera|nespresso|caf[eé]\b|dolce.?gusto|molinillo|espresso|barista", set()),
    "hogar": (r"l[aá]mpara|manta|coj[ií]n|vela|decoraci|aspirador|robot aspirador|purificador|edred[oó]n|s[aá]bana|toalla", set()),
    "belleza": (r"perfume|eau de|colonia|maquillaje|crema|s[eé]rum|labial|neceser", {"belleza"}),
    "cuidado": (r"afeitadora|depiladora|cepillo el[eé]ctrico|secador|plancha de pelo|moldeador|oral-?b|sonicare|cortapelos|barbero|oneblade|masajeador", set()),
    "moda": (r"bolso|cartera|bufanda|gorro|guantes|sudadera|chaqueta|abrigo|jersey|camisa|vestido", {"moda"}),
    # Solo zapatillas: con la categoría «calzado» entraban botas y botines (11-dic-2026)
    "zapatillas": (r"zapatilla|sneaker|deportivas\b|trainers?\b", set()),
    "relojes": (r"\breloj|smartwatch|\bwatch\b", set()),
    "musica": (r"auricular|altavoz|cascos|tocadiscos|barra de sonido|guitarra|ukelele|micr[oó]fono|\bdj\b", set()),
    "lectura": (r"kindle|e-?reader|libro|l[aá]mpara de lectura", set()),
    "foto": (r"c[aá]mara|instax|gopro|\bdji\b|osmo|objetivo|tr[ií]pode", set()),
    "viajes": (r"maleta|mochila|neceser|power ?bank|bater[ií]a externa|almohada de viaje|bolsa de viaje", set()),
    "mascotas": (r"perro|gato|mascota|rascador|comedero", {"mascotas"}),
    "juguetes": (r"juguete|lego|playmobil|barbie|mu[ñn]eca|peluche|hot wheels|funko|nerf|puzzle|juego de mesa|play-?doh", {"juguetes"}),
    "bricolaje": (r"taladro|atornillador|herramienta|parkside|sierra|amoladora|lijadora|bricolaje", {"herramientas"}),
    "jardin": (r"jard[ií]n|manguera|cortac[eé]sped|barbacoa|terraza|maceta", set()),
    "juegosmesa": (r"juego de mesa|puzzle|puzle|monopoly|cartas|juego de dados|\d\s*jugadores", set()),
}
_REGALO_GUSTO_RX = {k: _re.compile(rx, _re.I) for k, (rx, _c) in _REGALO_GUSTOS.items()}
# «Deporte» a secas incluye cada deporte concreto (un reloj Polar «Fitness GPS» no contaba)
# pero no los deportes electrónicos (unos auriculares gaming Razer sí contaban).
_RG_SUBDEPORTES = ("running", "padel", "montana", "ciclismo", "fitness")
_RG_NO_DEPORTE = _re.compile(r"deportes? electr[oó]nic|e-?sports|gaming|gamer", _re.I)


def _rg_coinciden(t: str, cat: str, gustos: list) -> list:
    """Gustos de la persona con los que encaja un producto."""
    out = []
    for g in gustos:
        si = bool(_REGALO_GUSTO_RX[g].search(t)) or cat in _REGALO_GUSTOS[g][1]
        if g == "deporte":
            si = ((si or any(_REGALO_GUSTO_RX[x].search(t) for x in _RG_SUBDEPORTES))
                  and not _RG_NO_DEPORTE.search(t))
        if si:
            out.append(g)
    return out


# Con gustos elegidos, lo que no encaja con ninguno solo entra si faltan ideas (menos de
# _RG_MIN_CON_GUSTO) y si es un regalo personal de los de siempre. El 11-dic-2026, para
# «pareja, mujer, deporte + café + zapatillas», 41 de 54 candidatas no tenían nada que ver
# (volante Logitech G29, teclado y ratón gaming, fuente de alimentación, router, microondas)
# y la IA acabó proponiendo el volante y un altavoz.
_RG_MIN_CON_GUSTO = 8
_RG_RELLENO_MAX = 16
_RG_CLASICO = _re.compile(
    r"perfume|eau de|colonia|fragancia|\breloj|smartwatch|auricular|earbuds|\bbolso|cartera|"
    r"bufanda|gafas de sol|\bjoya|pendientes|collar|kindle|instax|c[aá]mara instant[aá]nea|"
    r"set de regalo|estuche de regalo", _re.I)
# Piezas y aparatos que no son un regalo para nadie (salvo que encajen con un gusto)
_RG_NO_PERSONAL = _re.compile(
    r"router|repetidor|\bmesh\b|fuente de alimentaci|tarjeta gr[aá]fica|placa base|memoria ram|"
    r"procesador|impresora|t[oó]ner|\bnas\b|switch de red|\bsai\b|cubierta|integrable", _re.I)
# Nichos que no tienen gusto en el cuestionario y se colaban por «deportivo»: un visor de
# caza o un casco de equitación para una «pareja deportista»
_RG_NICHO = _re.compile(
    r"\barmas?\b|rifle|escopeta|carabina|\bcaza\b|tiro deportivo|munici[oó]n|solognac|"
    r"\bpesca\b|caperlan|\bcarretes?\b|señuelo|equitaci[oó]n|fouganza", _re.I)
# ── Mapa de coherencia del asistente (3-dic-2026) ─────────────────────────────────
# Cada ruta del cuestionario acaba en un SEGMENTO y el segmento decide qué productos son
# aptos (filtro duro); gustos y estilo solo ordenan. Antes eran reglas sueltas y se
# colaban incoherencias: un videojuego de Nintendo para el bautizo de un bebé (los
# videojuegos están en la categoría "juguetes" y "juguetes" valía para un bebé), ningún
# videojuego para el adulto que los pedía (el mismo motivo, al revés), zapatillas "Mujer"
# para un padre… El cuestionario sabe enumerar todas sus rutas (rgMapa() en index.html)
# y scripts/regalo_mapa.py las pasa todas por aquí y comprueba lo que sale.
#
#   bebe     0-2 años, nacimiento, bautizo → solo de bebé: juguete de bebé, peluche,
#            ropa de bebé, puericultura. Nada con edad recomendada de 3 años o más.
#   peque    3-5   → juguetes hasta 5 años, peluches, ropa infantil de su talla. Sin
#            videojuegos ni pantallas.
#   nino     6-9   → juguetes de su edad, videojuegos, deporte y ropa infantil.
#   preteen  10-13 → + tecnología personal (tablet, auriculares, reloj, cámara…).
#   teen     14-17 → casi como un adulto: sin alcohol ni nada íntimo, sin juguetes de niño.
#   adulto / mayor → sin cosas de bebé ni de niño (salvo que pida juguetes o juegos de
#            mesa). Los videojuegos también son de adultos.
#   dos      regalo para una pareja (aniversario de los padres, unos amigos) → nada
#            personal con talla o con género.
#   hogar    boda y casa nueva → solo para la casa.
# En todos: si se sabe el género, fuera lo marcado para el otro ("Mujer Zapatillas").
_RG_BEBE = _re.compile(
    r"\bbeb[eé]s?\b|\bmeses\b|reci[eé]n nacido|fisher.?price|chicco|lupilu|pr[eé]natal|sonajero|"
    r"mordedor|\bbaby\b|\bduplo\b|primera infancia|gimnasio (?:de actividades|para beb)|"
    r"m[oó]vil de cuna|infantino|\bnewborn\b", _re.I)
_RG_PUERICULTURA = _re.compile(
    r"vigilabeb|portabeb|cambiador|esterilizador|sacaleches|calientabiber|silla de (?:coche|paseo|auto)|"
    r"cochecito|carrito de beb|\btronas?\b|biber[oó]n|chupete|\bcunas?\b|minicuna|colecho|"
    r"saco de dormir|muselina|arrullo|hamaca (?:para )?beb|ba[ñn]era (?:para )?beb|pañal", _re.I)
_RG_PELUCHE = _re.compile(r"(?<!de )\bpeluches?\b|doudou", _re.I)      # "abrigo DE peluche" no
_RG_RECUERDO = _re.compile(
    r"marco (?:de |para )?fotos|portafotos|hucha|caja de recuerdos|[aá]lbum|joyero|cajita|"
    r"personalizad|grabad|l[aá]mpara quitamiedos|proyector de estrellas", _re.I)
_RG_SOLO_ADULTOS = _re.compile(
    r"\bvinos?\b|cerveza|whisky|ginebra|\bron\b|vodka|licor|\bcava\b|champ[aá]n|lencer[ií]a|"
    r"preservativ|lubricante|vibrador|er[oó]tic|tabaco|vaper|cachimba|\bnavaja|machete|airsoft|"
    r"carabina|pistola de|bal[ií]n|ballesta", _re.I)
_RG_PERSONAL_ADULTO = _re.compile(          # cuidado personal y cosmética: no a menores de 14
    r"afeitadora|depiladora|depil|perfume|eau de|colonia|parfum|maquillaje|antiarrugas|s[eé]rum|"
    r"cortapelos|barbero|recortadora|oneblade|contorno de ojos|tinte|secador|moldeador|rizador|"
    r"alisador|plancha de pelo|cepillo (?:secador|alisador|de aire|moldeador)", _re.I)
# Videojuegos: el título no trae la edad PEGI. A un niño solo se le proponen franquicias
# familiares (o accesorios); de 10 a 17 años, fuera los de esta lista de juegos para adultos
_RG_VJ_FAMILIAR = _re.compile(
    r"mario|zelda|kirby|pok[eé]mon|animal crossing|minecraft|\blego\b|sonic|\bfc ?2\d|fifa|"
    r"ea sports fc|nba 2k|just dance|splatoon|yoshi|donkey kong|luigi|peppa|patrulla canina|"
    r"paw patrol|disney|pixar|crash|spyro|rayman|sackboy|ratchet|astro bot|rocket league|"
    r"gran turismo|\bf1\b|hot wheels|\bcars\b|party|switch sports|pikmin|bluey|barbie|toy story|"
    r"frozen|overcooked|my hero|captain toad|princess peach|plants vs", _re.I)
_RG_VJ_ADULTO = _re.compile(
    r"god of war|call of duty|black ops|warzone|rainbow six|grand theft|\bgta\b|resident evil|"
    r"mortal kombat|last of us|assassin|battlefield|\bdoom\b|dead space|silent hill|elden ring|"
    r"dark souls|cyberpunk|red dead|hitman|far cry|diablo|bloodborne|sekiro|metal gear|ghost of|"
    r"stellar blade|wolfenstein|dying light|alan wake|lies of p|witcher|\bufc\b|tekken|"
    r"street fighter|demon slayer|kimetsu|star wars zero|\bsaros\b|final fantasy|evil within|"
    r"outlast|dead island|days gone|until dawn|callisto|atomic heart|\bhalo\b|gears of war|"
    r"destiny|borderlands|\bmafia\b|sniper|zombi|horror|terror|pegi ?1[68]|\+18", _re.I)
_RG_VJ_ACCESORIO = _re.compile(r"\bmando\b|auricular|volante|cargador|funda|soporte|base de carga|"
                               r"dualsense|joy-?con|gamepad|tarjeta (?:de )?memoria|c[aá]mara", _re.I)
# Cualquier cosa ligada a una consola (juego, accesorio o la consola): "pantallas"
_RG_PLATAFORMA = _re.compile(r"nintendo switch|switch 2|switch (?:oled|lite)|\bps[45]\b|playstation|"
                             r"\bxbox\b", _re.I)
_RG_TECNO_ADULTO = _re.compile(             # trabajo, casa o pantalla grande: no a un niño
    r"port[aá]til|monitor|televisor|smart ?tv|\btv\b|router|repetidor|impresora|t[oó]ner|"
    r"disco duro|\bssd\b|\bnas\b|proyector|barra de sonido|smartphone|\bm[oó]vil\b|iphone|"
    r"galaxy [asz]\d|tarjeta gr[aá]fica|procesador|placa base|memoria ram|c[aá]mara de vigilancia|"
    r"videoportero|intercom|tablet|\bipad\b", _re.I)
_RG_TAREAS = _re.compile(                   # electrodomésticos y tareas: para una casa
    r"aspirador|fregona|friegasuelos|plancha|centro de planchado|freidora|cafetera|batidora|"
    r"robot de cocina|microondas|horno|tostadora|hervidor|sart[eé]n|\bolla|cacerola|cuchillos?|"
    r"taladro|atornillador|amoladora|sierra|lijadora|cortac[eé]sped|desbrozadora|hidrolimpiadora|"
    r"soplador|purificador|deshumidificador|ventilador|calefactor|estufa|radiador|barbacoa|manguera", _re.I)
_RG_INFANTIL = _re.compile(
    r"\bniñ[oa]s?\b|infantil|\bkids?\b|junior|\bjr\.?\b|para los m[aá]s peques|\bbeb[eé]|"
    r"\b(?:boys?|girls?)\b|juvenil|escolar", _re.I)
_RG_ROPA = _re.compile(
    r"zapatilla|sneaker|\bbotas?\b|botines?|sandalia|zapato|chancla|camiseta|camisa|sudadera|"
    r"jersey|chaqueta|abrigo|parka|plum[ií]fero|cazadora|pantal[oó]n|vaquero|\bjeans?\b|falda|"
    r"vestido|ch[aá]ndal|mallas|leggings|\bpolo\b|bermuda|pijama|bañador|bikini|calcet|"
    r"sujetador|bolso|cartera|mochila|gorra|gorro|bufanda|guantes|cintur[oó]n|body\b|pelele|"
    r"\bshorts?\b|zuecos?|leotardos|braguita|calzoncillo", _re.I)
_RG_APRENDER = _re.compile(
    r"educativ|\bstem\b|ciencia|experimento|construcci|\blego\b|puzzle|puzle|libro|robot|program|"
    r"microscopio|telescopio|manualidad|pintura|dibujo|plastilina|play-?doh|pizarra|abecedario|"
    r"n[uú]meros|instrumento|piano|guitarra", _re.I)
_RG_MOVERSE = _re.compile(
    r"bici|patinete|patines|monopat|skate|bal[oó]n|pelota|porter[ií]a|cama el[aá]stica|columpio|"
    r"tobog[aá]n|correpasillos|triciclo|canasta|raqueta|\bpala\b|deport", _re.I)
_RG_MUJER = _re.compile(r"\bmujer(?:es)?\b|\bwom[ae]n'?s?\b|\bfemenin[oa]\b|\bseñora\b|\bdama\b|"
                        r"\bniñas?\b|\bgirls?\b|\bchica\b", _re.I)
_RG_HOMBRE = _re.compile(r"\bhombres?\b|\bmen'?s?\b|\bman\b|\bmasculin[oa]\b|\bcaballero\b|"
                         r"\bpara niño\b(?! y)|\bboys?\b|\bchico\b", _re.I)   # "niños" a secas es genérico
# Sin decirlo, el producto ya tiene género: a una abuela no se le regala una afeitadora de barba
_RG_MUJER_IMPL = _re.compile(r"\bvestidos?\b|\bfalda|tac[oó]n|tacones|maquillaje|pintalabios|labial|"
                             r"r[ií]mel|sujetador|bikini|braguita|\blady\b|\bfemme\b|\bwoman\b", _re.I)
# Perfumes: «Davidoff Cwm» (Cool Water Man) salía para una madre (11-dic-2026)
_RG_HOMBRE_IMPL = _re.compile(r"\bbarbas?\b|afeitadora(?! (?:femenina|para mujer|corporal))|cortapelos|"
                              r"barbero|bigote|after ?shave|calzoncillo|\bboxer\b|\bhomme\b|\bcwm\b|"
                              r"cool water (?:man|men)\b|\bpour lui\b", _re.I)
_RG_HOGAR_TECH = _re.compile(r"\bring\b|\bblink\b|c[aá]mara (?:exterior|interior|ip|de seguridad)|"
                             r"vigilancia|alarma|cerradura|enchufe inteligente|bombilla inteligente|"
                             r"dom[oó]tic|termostato|videoportero|intercom|echo (?:dot|show|pop)", _re.I)
_RG_PERSONAL_TECH = _re.compile(r"\breloj|smartwatch|auricular|earbuds|\bcascos\b|pulsera de actividad|"
                                r"smartphone|\bm[oó]vil\b|\bbuds\b", _re.I)
# Edad recomendada o talla por edad que dice el título → años (meses → 0)
_RG_EDAD_RX = [
    (_re.compile(r"\d{1,2}\s*(?:-|a)\s*\d{1,2}\s*meses|\+?\s*\d{1,2}\s*meses", _re.I), False),
    (_re.compile(r"(?:a partir de|desde|mayores de|m[aá]s de)\s*(\d{1,2})\s*años", _re.I), True),
    (_re.compile(r"\+\s*(\d{1,2})\s*años", _re.I), True),
    (_re.compile(r"(\d{1,2})\s*años\s*(?:o m[aá]s|y m[aá]s|\+|en adelante)", _re.I), True),
    (_re.compile(r"(?:niñ[oa]s?|kids?|junior)\s+(?:de\s+)?(\d{1,2})\s*(?:-|a|y)\s*\d{1,2}\s*años", _re.I), True),
    (_re.compile(r"\((\d{1,2})(?:\s*-\s*\d{1,2})?\s*años\)", _re.I), True),
    (_re.compile(r"(?<![\w.,/])(\d{1,2})\s*\+(?!\s*jugador)(?=\s|$|,|\))", _re.I), True),
]


def _rg_edad(t: str) -> int | None:
    edades = []
    for rx, con_num in _RG_EDAD_RX:
        for m in rx.finditer(t):
            edades.append(int(m.group(1)) if con_num else 0)
    return min(edades) if edades else None


_rg_clase_cache: dict = {}


def _rg_clase(t: str, cat: str) -> dict:
    """Qué es un producto, a efectos de a quién se le puede regalar."""
    clave = (t, cat)
    if clave in _rg_clase_cache:
        return _rg_clase_cache[clave]
    # "Nintendo - PGA Tour 2K25 Switch 2.", "Assassin's Creed Shadows (Switch 2)": con la
    # plataforma en el título y sin ser un accesorio, es un juego
    plataforma = bool(_RG_PLATAFORMA.search(t))
    videojuego = bool(_NAV_VIDEOJUEGO.search(t) or (plataforma and not _RG_VJ_ACCESORIO.search(t)))
    ropa = cat in ("moda", "calzado") or bool(_RG_ROPA.search(t))
    # _NAV_NO: "Reloj GPS con FC en la Muñeca" no es una muñeca
    juguete = not videojuego and (cat == "juguetes" or bool(_NAV_JUGUETE.search(t) and not _NAV_NO.search(t)))
    infantil = bool(_RG_INFANTIL.search(t))
    m, h = bool(_RG_MUJER.search(t)), bool(_RG_HOMBRE.search(t))
    if not m and not h and "(zapatillas)" in t.lower():
        # Padel Market marca el género con una M o una W suelta: «ADIZERO UBERSONIC 5 M
        # Lucid Pink (Zapatillas)» es de hombre y se proponía a una mujer (11-dic-2026)
        pm = _re.search(r"(?<=\s)([MW])(?=\s|$)", t)
        if pm:
            m, h = pm.group(1) == "W", pm.group(1) == "M"
    if not m and not h:                  # sin decirlo: afeitadora de barba, vestido…
        m, h = bool(_RG_MUJER_IMPL.search(t)), bool(_RG_HOMBRE_IMPL.search(t))
    c = {
        "videojuego": videojuego, "pantallas": videojuego or plataforma,
        "consola": bool(_re.search(r"\bconsola\b", t, _re.I)),
        "vj_familiar": bool(_RG_VJ_FAMILIAR.search(t)), "vj_adulto": bool(_RG_VJ_ADULTO.search(t)),
        "vj_accesorio": bool(_RG_VJ_ACCESORIO.search(t)),
        "lego": bool(_re.search(r"\blego\b", t, _re.I)) and not _re.search(r"duplo", t, _re.I),
        "gaming": bool(_re.search(r"gaming|gamer", t, _re.I)),
        "hogar_tech": bool(_RG_HOGAR_TECH.search(t)),
        "personal_tech": bool(_RG_PERSONAL_TECH.search(t))
                         and not _re.search(r"d[uú]o\b|pack de 2|2 unidades|para dos|pareja", t, _re.I),
        "juguete": juguete, "bebe": bool(_RG_BEBE.search(t)),
        "puericultura": bool(_RG_PUERICULTURA.search(t)), "peluche": bool(_RG_PELUCHE.search(t)),
        "recuerdo": bool(_RG_RECUERDO.search(t)), "solo_adultos": bool(_RG_SOLO_ADULTOS.search(t)),
        "personal_adulto": bool(_RG_PERSONAL_ADULTO.search(t)),
        "tecno_adulto": bool(_RG_TECNO_ADULTO.search(t)), "tareas": bool(_RG_TAREAS.search(t)),
        "infantil": infantil, "ropa": ropa, "talla": bool(_REGALO_TALLA.search(t)),
        "aprender": bool(_RG_APRENDER.search(t)), "moverse": bool(_RG_MOVERSE.search(t)),
        "mascotas": cat == "mascotas", "deporte": cat == "deportes", "tecno": cat == "tecnologia",
        "hogar": cat in ("hogar", "herramientas"),
        "no_regalo": bool(_REGALO_NO_REGALO.search(t)),
        "genero": "" if (_re.search(r"unisex", t, _re.I) or m == h) else ("mujer" if m else "hombre"),
        "edad": _rg_edad(t) if (juguete or infantil or ropa or videojuego) else None,
    }
    if len(_rg_clase_cache) > 50_000:
        _rg_clase_cache.clear()
    _rg_clase_cache[clave] = c
    return c


def _regalo_segmento(ocasion: str, para: str, plural: bool, emin: int, emax: int) -> str:
    if ocasion in ("boda", "casa"):
        return "hogar"
    if para.startswith("bebe") or ocasion in ("nacimiento", "bautizo") or emax <= 2:
        return "bebe"
    if emax <= 5:
        return "peque"
    if emax <= 9:
        return "nino"
    if emax <= 13:
        return "preteen"
    if emax <= 17:
        return "teen"
    if plural:
        return "dos"
    return "mayor" if emin >= 60 else "adulto"


_SEG_NINOS = {"bebe", "peque", "nino", "preteen"}
_SEG_MENORES = _SEG_NINOS | {"teen"}


def _rg_talla_bebe(t: str) -> bool:
    """Ropa de bebé de verdad (0-2 años): pie ≤ 25 o hasta 98 cm. Foot Locker llama
    "Bebé" hasta la talla 35."""
    m = _re.search(r"(\d{2,3})\s*-\s*(\d{2,3})\s*cm", t, _re.I)
    if m:
        return int(m.group(2)) <= 98
    m = _re.search(r"talla\s*(\d{2}(?:[.,]\d)?)\b", t, _re.I)
    if m:
        return float(m.group(1).replace(",", ".")) <= 25
    return True


def _rg_apto(seg: str, c: dict, t: str, gustos: list, coinciden: list, genero: str,
             emin: int, emax: int) -> bool:
    """Filtro duro del mapa: ¿se le puede regalar esto a este segmento?"""
    juega = "juguetes" in gustos or "juegosmesa" in gustos
    e = c["edad"]
    if c["solo_adultos"] and (seg in _SEG_MENORES or emin < 18):
        return False
    if c["mascotas"] and ("mascotas" not in gustos or seg in _SEG_NINOS or seg == "hogar"):
        return False                     # cosas para perros/gatos solo a quien tiene animales
    if c["videojuego"] and not c["vj_accesorio"]:
        if seg == "nino" and (c["vj_adulto"] or not c["vj_familiar"]):
            return False                 # a 6-9 años, solo juegos familiares
        if seg in ("preteen", "teen") and c["vj_adulto"]:
            return False
    if c["hogar_tech"] and seg in _SEG_MENORES:
        return False                     # una cámara Ring no es un regalo de comunión
    if genero in ("hombre", "mujer") and c["genero"] and c["genero"] != genero and seg not in ("dos", "hogar"):
        return False
    if seg == "bebe":
        if (c["pantallas"] or c["consola"] or c["tecno_adulto"] or c["tareas"]
                or c["personal_adulto"] or (e is not None and e >= 3)):
            return False
        if c["ropa"]:
            return c["bebe"] and _rg_talla_bebe(t)
        return c["bebe"] or c["puericultura"] or c["peluche"] or (c["juguete"] and e is not None and e <= 2)
    if seg == "peque":
        if (c["pantallas"] or c["consola"] or c["tecno_adulto"] or c["tareas"] or c["personal_adulto"]
                or c["puericultura"] or c["tecno"]):
            return False
        if c["bebe"] and not (c["juguete"] and e is not None and e >= 1):
            return False
        if c["ropa"]:                    # ropa infantil de SU talla
            return c["infantil"] and e is not None and emin - 1 <= e <= emax + 1
        if e is not None and e > 5:
            return False
        if c["lego"] and e is None:
            return False                 # LEGO sin edad: casi siempre 6+ (Duplo sí)
        if c["juguete"] or c["peluche"]:
            return True
        return c["infantil"] and not c["tecno"] and e is not None and emin - 1 <= e <= emax + 1
    if seg in ("nino", "preteen"):
        if (c["tareas"] or c["personal_adulto"] or c["puericultura"] or c["bebe"]
                or (c["peluche"] and seg == "preteen" and not juega)):
            return False
        if c["tecno_adulto"] and not (c["infantil"] or (seg == "preteen" and _re.search(r"tablet|\bipad\b", t, _re.I))):
            return False
        if c["ropa"]:
            return c["infantil"] and (e is None or emin - 1 <= e <= emax + 1)
        if e is not None and (e > emax or e < emin - 5):
            return False                 # para más mayores, o de niño mucho más pequeño
        if seg == "nino":
            return (c["juguete"] or c["videojuego"] or c["consola"] or c["peluche"] or c["infantil"]
                    or (c["deporte"] and c["moverse"]) or bool(coinciden))
        return (c["juguete"] or c["videojuego"] or c["consola"] or c["infantil"] or c["tecno"]
                or c["deporte"] or bool(coinciden))
    if seg == "teen":
        if c["bebe"] or c["puericultura"] or c["tareas"]:
            return False
        if (c["juguete"] or c["peluche"]) and not (juega or (e is not None and e >= 12)):
            return False
        if c["ropa"] and c["infantil"] and not (e is not None and e >= 12):
            return False                 # ropa de niño
        return True
    if seg in ("adulto", "mayor", "dos"):
        if c["bebe"] or c["puericultura"]:
            return False
        if c["infantil"] and (c["ropa"] or not juega):
            return False
        if (c["juguete"] or c["peluche"]) and not (juega or (e is not None and e >= 14)):
            return False
        if seg == "dos" and (c["ropa"] or c["talla"] or c["personal_adulto"] or c["genero"]
                             or c["pantallas"] or c["consola"] or c["gaming"] or c["personal_tech"]):
            return False                 # regalo para dos: nada personal ni de una sola persona
        return True
    if seg == "hogar":
        if (c["ropa"] or c["personal_adulto"] or c["juguete"] or c["pantallas"] or c["consola"]
                or c["peluche"] or c["bebe"] or c["puericultura"] or c["infantil"]):
            return False
        return c["hogar"] or c["tareas"] or bool(coinciden)
    return True


# Estilo elegido → qué productos suben en la lista (no filtra: el segmento ya lo hizo)
_RG_ESTILO_BOOST = {
    "juguete":  lambda c: c["juguete"] or c["peluche"],
    "papas":    lambda c: c["puericultura"] or (c["bebe"] and not c["juguete"] and not c["peluche"]),
    "recuerdo": lambda c: c["peluche"] or c["recuerdo"],
    "jugar":    lambda c: c["juguete"] or c["videojuego"] or c["consola"],
    "aprender": lambda c: c["aprender"],
    "moverse":  lambda c: c["moverse"] or c["deporte"],
}
# Estilo → cómo se lo contamos a la IA (la web manda la clave)
_REGALO_ESTILOS = {
    "juguete": "un juguete o un peluche para el bebé", "papas": "algo práctico para los papás",
    "recuerdo": "un detalle bonito de recuerdo", "jugar": "algo para jugar y divertirse",
    "aprender": "algo para aprender o crear", "moverse": "algo para moverse o jugar fuera",
    "practico": "algo práctico, que use a diario", "original": "algo original que sorprenda",
    "capricho": "un capricho de marca", "util": "algo útil para el día a día",
}
_REGALO_SEGMENTOS_TXT = {
    "bebe": "un bebé de 0 a 2 años", "peque": "un niño pequeño de 3 a 5 años",
    "nino": "un niño de 6 a 9 años", "preteen": "un niño de 10 a 13 años",
    "teen": "un adolescente de 14 a 17 años", "adulto": "una persona adulta",
    "mayor": "una persona mayor", "dos": "una pareja (regalo para los dos)",
    "hogar": "una casa (regalo para el hogar de una pareja o familia)",
}
# Lo que no se regala nunca, aunque esté en oferta y encaje por categoría
_REGALO_NO_REGALO = _re.compile(
    r"frigor[ií]fico|congelador|lavadora|lavavajillas|secadora\b|horno integr|placa (?:de )?(?:inducci|vitro|gas)|"
    r"campana extractora|\bgrifo|termo el[eé]ctrico|calentador|caldera|radiador|aire acondicionado|"
    r"colch[oó]n|somier|inodoro|mampara|recambio|repuesto|filtro de|cartucho|t[oó]ner|neum[aá]tico|"
    r"aceite (?:de )?motor|bater[ií]a de coche|bolsas de aspirador|pienso|arena para|"
    r"hal[oó]gena|\b(?:h[1-9]|900[56])\b", _re.I)     # bombillas de faro de coche
# Tipo de producto, para no recomendar 8 auriculares: el orden importa (la primera que encaja)
_REGALO_TIPOS = [(k, _re.compile(rx, _re.I)) for k, rx in [
    ("videojuego", r"videojuego|\s-\s(?:nintendo switch|switch 2|ps[45]|playstation [45]|xbox)\b"),
    ("mochila", r"mochila|bolso|bandolera|ri[ñn]onera|cartera|monedero"),
    ("maleta", r"maleta|trolley|bolsa de viaje"),
    ("auriculares", r"auricular|\bcascos\b|earbuds|airpods|headphones?"),
    ("altavoz", r"altavoz|barra de sonido|speaker"),
    ("reloj", r"smartwatch|\breloj|\bwatch\b|pulsera de actividad|forerunner"),
    ("zapatillas", r"zapatillas?|sneakers?|deportivas"),
    ("calzado", r"\bbotas?\b|botines?|sandalias?|zapatos?|mocasines?|chanclas?"),
    ("cafetera", r"cafetera|nespresso|dolce.?gusto|espresso"),
    ("freidora", r"freidora"),
    ("robot_cocina", r"robot de cocina|batidora|amasadora|kitchenaid|procesador de alimentos|creami|heladera"),
    ("menaje", r"sart[eé]n|\bolla|cacerola|cazo\b|bater[ií]a de cocina|cuchillos?"),
    ("perfume", r"perfume|eau de|colonia|fragancia"),
    ("afeitado", r"afeitadora|cortapelos|recortadora|oneblade|barbero|depiladora"),
    ("pelo", r"secador|plancha de pelo|moldeador|airwrap|rizador|cepillo de aire|cepillo (?:reparador|alisador)"),
    ("dental", r"cepillo (?:de dientes |dental )?el[eé]ctrico|oral-?b|sonicare|irrigador"),
    ("cosmetica", r"crema|s[eé]rum|maquillaje|labial|m[aá]scara de pesta|contorno"),
    ("camara", r"c[aá]mara|instax|gopro|objetivo"),
    ("tablet", r"tablet|ipad|e-?reader|kindle"),
    ("portatil", r"port[aá]til|laptop|macbook|chromebook"),
    ("movil", r"smartphone|m[oó]vil|iphone"),
    ("pantalla", r"monitor|televisor|\btv\b|proyector"),
    ("consola", r"consola|nintendo switch|playstation|\bps5\b|xbox"),
    ("mando", r"\bmando\b|gamepad|volante"),
    ("teclado_raton", r"teclado|rat[oó]n"),
    ("aspirador", r"aspirador|fregona|friegasuelos|escoba"),
    ("plancha", r"plancha|centro de planchado|vaporizador"),
    ("lego", r"\blego\b"),
    ("playmobil", r"playmobil"),
    ("muneca", r"mu[ñn]ecas?\b|barbie|nenuco"),
    ("peluche", r"peluche"),
    ("juego_mesa", r"juego de mesa|puzzle|puzle|monopoly"),
    ("chaqueta", r"chaqueta|abrigo|plum[ií]fero|parka|cortavientos|softshell|chubasquero|forro polar"),
    ("sudadera", r"sudadera|jersey|su[eé]ter|hoodie"),
    ("camiseta", r"camiseta|\bpolo\b|camisa"),
    ("pantalon", r"pantal[oó]n|mallas|leggings|vaqueros|\bjeans\b"),
    ("herramienta", r"taladro|atornillador|amoladora|sierra|lijadora|herramienta"),
    ("lampara", r"l[aá]mpara|tira led|bombilla"),
    ("textil_hogar", r"manta|edred[oó]n|s[aá]banas?|toallas?|coj[ií]n|n[oó]rdico|almohada"),
    ("bici", r"\bbici|bicicleta|patinete"),
    ("gimnasio", r"mancuerna|kettlebell|esterilla|pesas"),
    ("raqueta", r"p[aá]del|raqueta|\bpala\b"),
]]


def _regalo_tipo(titulo: str, categoria: str = "") -> str:
    """Tipo de producto ('auriculares', 'cafetera'…). Si no se reconoce, la categoría y la
    primera palabra del título (suele ser la marca): también reparte la variedad."""
    t = titulo or ""
    for k, rx in _REGALO_TIPOS:
        if rx.search(t):
            return k
    w = _re.findall(r"[a-záéíóúñü]+", t.lower())
    return f"otro:{categoria}:{w[0] if w else ''}"


_REGALO_TIPO_MAX_CANDIDATOS = 8   # de los 120 que ve la IA
_REGALO_TIPO_MAX_FINAL = 2        # de los 6-8 que se enseñan


def _regalo_variado(pares: list, maximo: int = 8) -> list:
    """(deal, razón) en orden de preferencia → como mucho 2 del mismo tipo."""
    out, n = [], {}
    for d, razon in pares:
        k = d.get("_tipo") or _regalo_tipo(d.get("titulo"), d.get("categoria"))
        if n.get(k, 0) >= _REGALO_TIPO_MAX_FINAL:
            continue
        n[k] = n.get(k, 0) + 1
        out.append((d, razon))
        if len(out) >= maximo:
            break
    return out


_REGALO_TALLA = _re.compile(r"talla|\(\s*(?:xs|s|m|l|xl|xxl)\s*\)|,\s*(?:xs|s|m|l|xl|xxl)\s*$", _re.I)


class RegaloBody(BaseModel):
    ocasion: str = ""
    para: str = ""
    quien: str = ""        # descripción para la IA: "su padre", "una pareja de amigos que se casa"…
    plural: bool = False   # regalo para dos (novios, casa nueva, aniversario de otros)
    edad: str = ""         # "6-9", "40-75", "60+"… (la web la fija cuando es obvia)
    genero: str = ""
    gustos: list[str] = []
    presupuesto: str = "libre"
    estilo: str = ""


def _regalo_rango(txt: str, por_defecto: tuple) -> tuple:
    """'6-9' → (6, 9); '60+' → (60, 99); 'max20' → (0, 20); si no, el valor por defecto."""
    t = (txt or "").strip().lower()
    m = _re.fullmatch(r"(\d{1,4})\s*-\s*(\d{1,4})", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _re.fullmatch(r"(\d{1,4})\+", t)
    if m:
        return int(m.group(1)), 3000
    m = _re.fullmatch(r"max(\d{1,4})", t)
    if m:
        return 0, int(m.group(1))
    return por_defecto


def _regalo_puede_ia(ip: str) -> bool:
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _regalo_lock:
        if _regalo_cont["fecha"] != hoy:
            _regalo_cont.update({"fecha": hoy, "n": 0, "ip": {}})
        if _regalo_cont["n"] >= _REGALO_CAP_DIARIO or _regalo_cont["ip"].get(ip, 0) >= _REGALO_CAP_IP:
            return False
        _regalo_cont["n"] += 1
        _regalo_cont["ip"][ip] = _regalo_cont["ip"].get(ip, 0) + 1
        return True


def _regalo_edades(b: RegaloBody) -> tuple[int, int]:
    emin, emax = _REGALO_EDADES.get(b.edad) or _regalo_rango(b.edad, (18, 99))
    if b.para.startswith("bebe"):
        return 0, 2
    return emin, min(emax, 99)


def _regalo_filas(pmin: float, pmax: float) -> list:
    # Solo lo que sabemos que sigue: publicado hace <48 h o confirmado por un precio real
    # (feed o histórico) en las últimas 48 h (_verificar_navidad). Recomendar una oferta
    # agotada en la tienda es peor que recomendar menos.
    limite = (datetime.now(timezone.utc) - timedelta(hours=_NAV_VIVA_H)).isoformat()
    with _get_db() as con:
        return con.execute(
            """SELECT deal_id AS id, titulo, tienda, tipo, precio AS precio_actual, precio_original,
                      descuento_pct, imagen_url, url_afiliado AS url_affiliate,
                      COALESCE(categoria,'') AS categoria, COALESCE(deal_score,0) AS deal_score,
                      COALESCE(expirado,0) AS expirado, publicado_en AS timestamp
               FROM deals_publicados
               WHERE COALESCE(expirado,0) = 0 AND precio >= ? AND precio <= ? AND precio > 0
                 AND COALESCE(imagen_url,'') != '' AND COALESCE(categoria,'') != 'reacondicionados'
                 AND (publicado_en >= ? OR vivo_confirmado_en >= ?)
               ORDER BY deal_score DESC, publicado_en DESC LIMIT 6000""",
            (max(pmin, 5), pmax, limite, limite)).fetchall()


def _regalo_candidatos(b: RegaloBody, filas: list | None = None) -> list[dict]:
    """Preselección SIN IA: ofertas vivas con foto, dentro del presupuesto, APTAS para el
    segmento (mapa de coherencia, _rg_apto), ordenadas por gustos y estilo, variadas
    (tope por tienda, por tipo y una por modelo). `filas` permite reutilizar la consulta
    (scripts/regalo_mapa.py pasa miles de rutas)."""
    pmin, pmax = _REGALO_PRESUPUESTO.get(b.presupuesto) or _regalo_rango(b.presupuesto, (0, 3000))
    emin, emax = _regalo_edades(b)
    seg = _regalo_segmento(b.ocasion, b.para, b.plural, emin, emax)
    gustos = [g for g in b.gustos if g in _REGALO_GUSTOS] if seg != "bebe" else []
    if seg == "hogar":                   # regalo para una casa: estos cuentan siempre
        gustos += [g for g in ("hogar", "cocina", "cafe") if g not in gustos]
    genero = b.genero if b.genero in ("hombre", "mujer") and not b.plural else ""
    boost = _RG_ESTILO_BOOST.get(b.estilo)
    # El presupuesto manda por arriba; por abajo, si encaja con un gusto, vale algo más
    # barato: con 100-200 € y «café» no había ni una cafetera (las ofertas iban de 49 a 79 €).
    pmin_gusto = pmin * 0.6 if gustos else pmin
    # A la pareja no se le regala un centro de planchado ni un robot friegasuelos, salvo
    # que le guste la casa, la cocina o el café
    sin_tareas = b.para == "pareja" and not ({"hogar", "cocina", "cafe"} & set(gustos))
    if filas is None:
        filas = _regalo_filas(pmin_gusto, pmax)
    puntuados = []
    for r in filas:
        precio = float(r["precio_actual"] or 0)
        if not (max(pmin_gusto, 5) <= precio <= pmax):
            continue
        t = r["titulo"] or ""
        cat = r["categoria"]
        c = _rg_clase(t, cat)
        if c["no_regalo"] or _RG_NICHO.search(t):
            continue
        coinciden = _rg_coinciden(t, cat, gustos)
        if precio < max(pmin, 5) and not coinciden:
            continue
        if not coinciden and (_RG_NO_PERSONAL.search(t) or (sin_tareas and c["tareas"]) or c["gaming"]):
            continue                     # lo gaming, solo si pide videojuegos o tecnología
        if not _rg_apto(seg, c, t, gustos, coinciden, genero, emin, emax):
            continue
        punt = int(r["deal_score"] or 0) + min(int(r["descuento_pct"] or 0), 80) // 4
        if gustos and not coinciden:
            punt -= 60                   # sin ningún gusto en común: solo de relleno
        punt += 35 * len(coinciden)
        if precio < pmin:
            punt -= 20                   # por debajo del presupuesto: vale, pero detrás
        if boost and boost(c):
            punt += 50
        if c["talla"] and seg not in ("bebe", "peque", "nino"):
            punt -= 25                   # la ropa con talla es un regalo arriesgado (de niño, no tanto)
        if seg == "bebe" and (c["bebe"] or c["peluche"]):
            punt += 40
        puntuados.append((punt, r, coinciden))
    puntuados.sort(key=lambda x: -x[0])
    if gustos:
        con = [x for x in puntuados if x[2]]
        orden = []
        if len(gustos) > 1:              # cupo por gusto: que el café no quede bajo 60 palas
            cupo = max(12, 120 // len(gustos))
            for g in gustos:
                orden += [x for x in con if g in x[2]][:cupo]
        orden += con
        if len(con) < _RG_MIN_CON_GUSTO:
            # Relleno: a un adulto, solo regalos personales de los de siempre; a un niño o a
            # una pareja, lo que su segmento ya da por apto (juguetes de su edad, cosas
            # para los dos): para «niño de 6-9 + lectura» no hay ni un libro en oferta
            clasico = seg in ("adulto", "mayor", "teen")
            orden += [x for x in puntuados
                      if not x[2] and (not clasico or _RG_CLASICO.search(x[1]["titulo"] or ""))
                      ][:_RG_RELLENO_MAX]
    else:
        orden = puntuados
    out, por_tienda, por_tipo, familias = [], {}, {}, set()
    for punt, r, coinciden in orden:
        fam = _re.sub(r"[^a-z0-9 ]", "", (r["titulo"] or "").lower())[:28]
        tipo = _regalo_tipo(r["titulo"], r["categoria"])
        if (fam in familias or por_tienda.get(r["tienda"], 0) >= 18
                or por_tipo.get(tipo, 0) >= _REGALO_TIPO_MAX_CANDIDATOS):
            continue
        d = dict(r)
        familias.add(fam)
        por_tienda[d["tienda"]] = por_tienda.get(d["tienda"], 0) + 1
        por_tipo[tipo] = por_tipo.get(tipo, 0) + 1
        d["_gustos"] = coinciden
        d["_tipo"] = tipo
        d["_segmento"] = seg
        d["_bajo"] = float(r["precio_actual"] or 0) < pmin
        out.append(d)
        if len(out) >= 120:
            break
    return out


_REGALO_SYSTEM = """Eres el asistente de regalos de Flipazo, una web española de chollos con descuentos reales de al menos un 40%.
Te paso el perfil de la persona que va a recibir el regalo y una lista de ofertas disponibles HOY. Elige las 6 a 8 que mejor le van a gustar a esa persona para esa ocasión, pensando como alguien que la conoce: edad, relación, gustos, ocasión, presupuesto y estilo.
Reglas:
- Solo puedes elegir productos de la lista, por su id. No inventes nada.
- Prioriza que sea un buen regalo (algo que haga ilusión, que se pueda envolver, apropiado para la ocasión y la relación) por encima del descuento.
- Evita la ropa con talla salvo que encaje mucho; nada inapropiado para la edad o la relación (p. ej. nada íntimo para un compañero de trabajo).
- Variedad: como mucho 2 productos del mismo tipo (p. ej. 2 auriculares o 2 cafeteras). Mejor si son tipos distintos: un buen surtido de ideas.
- Si la persona tiene gustos, cada oferta trae "encaja_con" (sus gustos con los que encaja). Elige de las que encajan y reparte entre sus gustos: al menos una idea por gusto si hay alguna buena. Las de "encaja_con": "ninguno" son comodines: solo si faltan ideas. Nunca algo que no tenga nada que ver con ella (un volante de videojuegos o un altavoz para quien le gusta el deporte y el café, no).
- Si el perfil dice el género, nada pensado para el otro.
- "bajo_presupuesto": cuesta menos de lo previsto; vale si es un buen regalo para sus gustos.
- Si en la lista hay pocas cosas adecuadas, elige menos. Mejor 4 buenas que 8 regulares.
- "razon": una frase corta (máx. 110 caracteres), en español de España, cálida y concreta para ESTA persona. No repitas el precio ni el descuento.
- "resumen": una frase (máx. 90 caracteres) que resuma la idea de regalo, p. ej. "Para un padre runner que lo mide todo"."""

_REGALO_SCHEMA = {
    "type": "object",
    "properties": {
        "resumen": {"type": "string"},
        "sugerencias": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "razon": {"type": "string"}},
                "required": ["id", "razon"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["resumen", "sugerencias"],
    "additionalProperties": False,
}


def _regalo_cubre_gustos(elegidas: list, cands: list, gustos: list) -> list:
    """Tras la IA: si hay al menos 4 que encajan con sus gustos, fuera las que no; y si un
    gusto se ha quedado sin ninguna idea teniendo candidatas, entra la mejor de ese gusto."""
    if not gustos:
        return elegidas
    con = [x for x in elegidas if x[0].get("_gustos")]
    if len(con) >= 4:
        elegidas = con
    ids = {d["id"] for d, _ in elegidas}
    for g in gustos:
        if any(g in (d.get("_gustos") or []) for d, _ in elegidas):
            continue
        extra = next((d for d in cands if g in (d.get("_gustos") or []) and d["id"] not in ids), None)
        if not extra:
            continue
        if len(elegidas) >= 8:           # hace sitio quitando una de un gusto ya repetido
            for i in range(len(elegidas) - 1, -1, -1):
                otros = [x for j, x in enumerate(elegidas) if j != i]
                if all(any(h in (x[0].get("_gustos") or []) for x in otros)
                       for h in (elegidas[i][0].get("_gustos") or [])):
                    elegidas = otros
                    break
            else:
                continue
        elegidas = elegidas + [(extra, "")]
        ids.add(extra["id"])
    return elegidas


def _regalo_ia(b: RegaloBody, cands: list[dict]) -> dict | None:
    if not os.getenv("ANTHROPIC_API_KEY") or not cands:
        return None
    perfil = {
        "ocasion": _REGALO_OCASIONES.get(b.ocasion, b.ocasion[:40]),
        "para": (b.quien or "").strip()[:120] or _REGALO_PARA.get(b.para, b.para[:40]),
        "regalo_para_dos": bool(b.plural),
        "edad": b.edad[:10], "genero": b.genero[:15],
        "gustos": [g for g in b.gustos if g in _REGALO_GUSTOS] or ["no lo sabe"],
        "presupuesto_eur": b.presupuesto[:10],
        "estilo": _REGALO_ESTILOS.get(b.estilo, b.estilo[:60]),
        "es_para": _REGALO_SEGMENTOS_TXT.get(cands[0].get("_segmento", ""), ""),
    }
    # "Lego - PS4 Jurassic World" es un videojuego, no un LEGO para montar: se le dice a la IA
    gustos = [g for g in b.gustos if g in _REGALO_GUSTOS]
    lista = [{"id": f"c{i}", "producto": (d["titulo"] or "")[:110], "tienda": d["tienda"],
              "precio": round(float(d["precio_actual"] or 0), 2), "categoria": d["categoria"],
              **({"encaja_con": d.get("_gustos") or "ninguno"} if gustos else {}),
              **({"bajo_presupuesto": True} if d.get("_bajo") else {}),
              **({"es": "videojuego o accesorio de consola"}
                 if _rg_clase(d["titulo"] or "", d["categoria"])["pantallas"] else {})}
             for i, d in enumerate(cands, 1)]
    import anthropic
    client = anthropic.Anthropic()
    for modelo in _REGALO_MODELOS:
        try:
            # Haiku 5.5 puede razonar antes de contestar y ese razonamiento gastaba el
            # límite de salida: con 1.200 tokens el JSON llegaba vacío. Para elegir de una
            # lista no hace falta: desactivado (≈3 s) y margen de sobra por si acaso.
            resp = client.messages.create(
                model=modelo, max_tokens=3000, system=_REGALO_SYSTEM,
                thinking={"type": "disabled"},
                output_config={"format": {"type": "json_schema", "schema": _REGALO_SCHEMA}},
                messages=[{"role": "user", "content": json.dumps(
                    {"perfil": perfil, "ofertas": lista}, ensure_ascii=False)}],
            )
            text = next((x.text for x in resp.content if x.type == "text"), "")
            if resp.stop_reason == "max_tokens" or not text.strip():
                raise RuntimeError(f"respuesta incompleta (stop={resp.stop_reason})")
            data = json.loads(text)
            idx = {f"c{i}": d for i, d in enumerate(cands, 1)}
            elegidas, vistos = [], set()
            for s in data.get("sugerencias") or []:
                d = idx.get(str(s.get("id")))
                if d and d["id"] not in vistos:
                    vistos.add(d["id"])
                    elegidas.append((d, str(s.get("razon") or "")[:140]))
            elegidas = _regalo_cubre_gustos(elegidas, cands, gustos)
            elegidas = _regalo_variado(elegidas)
            if elegidas:
                return {"resumen": str(data.get("resumen") or "")[:120], "elegidas": elegidas}
        except Exception as e:
            print(f"⚠️  regalo IA ({modelo}): {str(e)[:160]}")
    return None


@app.post("/api/regalo")
def api_regalo(body: RegaloBody, request: Request):
    clave = hashlib.sha1(json.dumps(getattr(body, "model_dump", body.dict)(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    ahora = time.time()
    hit = _regalo_cache.get(clave)
    if hit and ahora - hit[0] < _REGALO_CACHE_S:
        return JSONResponse(content=hit[1])
    cands = _regalo_candidatos(body)
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or (request.client.host if request.client else "?"))
    ia = _regalo_ia(body, cands) if cands and _regalo_puede_ia(ip) else None
    if ia:
        elegidas, resumen, con_ia = ia["elegidas"], ia["resumen"], True
    else:
        elegidas, resumen, con_ia = _regalo_variado([(d, "") for d in cands]), "", False
    sugerencias = []
    for d, razon in elegidas:
        x = _normalize_deal_row({k: v for k, v in d.items() if not k.startswith("_")})
        x["razon"] = razon
        x["gustos"] = d.get("_gustos") or []
        sugerencias.append(x)
    out = {"resumen": resumen, "ia": con_ia, "sugerencias": sugerencias, "candidatos": len(cands)}
    try:
        with _get_db() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS regalo_consultas (
                ts TEXT, ocasion TEXT, para TEXT, edad TEXT, presupuesto TEXT, gustos TEXT,
                candidatos INTEGER, sugerencias INTEGER, ia INTEGER)""")
            con.execute("INSERT INTO regalo_consultas VALUES (?,?,?,?,?,?,?,?,?)",
                        (datetime.now(timezone.utc).isoformat(), body.ocasion[:30], body.para[:30],
                         body.edad[:10], body.presupuesto[:10], ",".join(body.gustos)[:200],
                         len(cands), len(sugerencias), 1 if con_ia else 0))
            con.commit()
    except Exception:
        pass
    if len(_regalo_cache) > 500:
        _regalo_cache.clear()
    _regalo_cache[clave] = (ahora, out)
    return JSONResponse(content=out)
