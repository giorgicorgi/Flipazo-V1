"""
scrapers/archivo.py — Nada de lo que vemos se borra sin quedar guardado.

La BD es la mesa de trabajo, no el archivo. price_history guarda de las tiendas AWIN en
modo histórico solo 45 días y solo lo de ≥100 €, porque con todo crecería ~1 M de filas
al día y no cabe en el disco. Hasta el 7-dic-2026 lo que salía de esa ventana se borraba:
las rebajas de verano de El Corte Inglés ya no existen. Desde entonces se guarda aquí,
comprimido y fuera de git (`archivo/` en el directorio de la app):

  precios/awin/AAAA-MM/AAAA-MM-DD.csv.gz           foto diaria de TODO el feed AWIN
                                                    (todas las tiendas y todos los precios)
  precios/td/<fid>/AAAA-MM/AAAA-MM-DD.csv.gz       foto diaria de cada feed de Tradedoubler
  catalogo/awin/AAAA-MM.csv.gz                     ficha de cada producto (título, marca,
  catalogo/td/<fid>/AAAA-MM.csv.gz                 EAN, categoría), una vez al mes
  price_history/AAAA-MM/AAAA-MM-DD.csv.gz          filas de la BD que se iban a podar sin
                                                    estar en ninguna foto (las de antes de esto)

Una foto es el PRIMER catálogo completo del día (como price_history, que guarda la
primera observación). Si la lectura del feed se corta, se guarda como `.parcial` y la
sustituye la siguiente lectura completa de ese día.

Coste medido el 7-dic-2026: un día de price_history de AWIN (950.252 filas) son 3,6 MB.

Además, `asegurar_registro_publicaciones()` crea `deal_eventos`: cada publicación, cambio
de precio, caducidad, reactivación y borrado de una oferta, con su fecha. Antes, al
republicar un producto (`INSERT OR REPLACE`) se perdía su publicación anterior: el
7-dic-2026 quedaban 17.706 filas de unas 34.900 publicaciones. Va con triggers de SQLite
para que lo registre cualquier camino que toque `deals_publicados` (pipeline, verificador,
panel de admin o una corrección a mano).
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

DIR = Path(os.getenv("FLIPAZO_ARCHIVO_DIR") or Path(__file__).resolve().parent.parent / "archivo")


def _mkdir(d: Path) -> None:
    """Crea la carpeta legible y escribible por el grupo: el pipeline corre como
    `flipazo` y la API como `root`, y los dos escriben aquí (los feeds TD los baja
    cualquiera de los dos)."""
    faltan = []
    p = d
    while not p.exists():
        faltan.append(p)
        p = p.parent
    d.mkdir(parents=True, exist_ok=True)
    for p in reversed(faltan):
        try:
            os.chmod(p, 0o2775)
        except OSError:
            pass


def _hoy() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def ruta_foto(fuente: str, fecha: str) -> Path:
    """fuente: 'awin' o 'td/<fid>'."""
    return DIR / "precios" / fuente / fecha[:7] / f"{fecha}.csv.gz"


def ruta_catalogo(fuente: str, mes: str) -> Path:
    return DIR / "catalogo" / fuente / f"{mes}.csv.gz"


class _Escritor:
    """CSV comprimido que se escribe aparte y solo aparece con su nombre al cerrarlo."""

    def __init__(self, final: Path, cabecera: list[str]):
        self.final = final
        _mkdir(final.parent)
        self.tmp = final.with_name(f".{final.name}.{os.getpid()}.tmp")
        self._fh = open(self.tmp, "wb")
        self._gz = gzip.GzipFile(fileobj=self._fh, mode="wb", compresslevel=6)
        self._txt = io.TextIOWrapper(self._gz, encoding="utf-8", newline="")
        self._w = csv.writer(self._txt)
        self._w.writerow(cabecera)
        self.filas = 0

    def fila(self, valores) -> None:
        self._w.writerow(valores)
        self.filas += 1

    def _cerrar_ficheros(self) -> None:
        for f in (self._txt, self._gz, self._fh):
            try:
                f.close()
            except Exception:
                pass

    def cerrar(self, destino: Path | None = None) -> Path | None:
        self._cerrar_ficheros()
        destino = destino or self.final
        try:
            os.chmod(self.tmp, 0o664)
            os.replace(self.tmp, destino)
            return destino
        except OSError as e:
            print(f"   ⚠️  archivo: no se pudo guardar {destino.name}: {e}")
            self.descartar()
            return None

    def descartar(self) -> None:
        self._cerrar_ficheros()
        try:
            os.unlink(self.tmp)
        except OSError:
            pass


class Foto:
    """Foto diaria de un feed: precios de hoy y, una vez al mes, la ficha de cada producto.

        foto = Foto("awin", ["tienda", "pid", ...], ["tienda", "pid", "titulo", ...])
        foto.precio([...]); foto.ficha([...])      # por cada fila (no hacen nada si ya está)
        foto.cerrar(completa=True)

    Si hoy ya hay una foto completa no escribe nada: así no importa cuántas veces al
    día se lea el feed.
    """

    def __init__(self, fuente: str, cab_precios: list[str], cab_catalogo: list[str] | None = None):
        self.fuente = fuente
        hoy = _hoy()
        self._p = self._c = None
        try:
            final = ruta_foto(fuente, hoy)
            if not final.exists():
                self._p = _Escritor(final, cab_precios)
            cat = ruta_catalogo(fuente, hoy[:7])
            if cab_catalogo and not cat.exists():
                self._c = _Escritor(cat, cab_catalogo)
        except Exception as e:
            print(f"   ⚠️  archivo {fuente}: no se pudo abrir la foto de hoy: {e}")

    @property
    def activa(self) -> bool:
        return self._p is not None or self._c is not None

    def precio(self, valores) -> None:
        if self._p is not None:
            self._p.fila(valores)

    def ficha(self, valores) -> None:
        if self._c is not None:
            self._c.fila(valores)

    def cerrar(self, completa: bool = True) -> None:
        if self._p is not None:
            if self._p.filas == 0:
                self._p.descartar()            # un feed vacío es un fallo, no una foto
            elif completa:
                if self._p.cerrar():
                    parcial = self._p.final.with_name(self._p.final.name.replace(".csv.gz", ".parcial.csv.gz"))
                    try:
                        parcial.unlink()
                    except OSError:
                        pass
                    print(f"   🗄️  Archivo {self.fuente}: {self._p.filas:,} precios de hoy guardados")
            else:
                # Corte a mitad de lectura: se guarda lo leído, pero sin ocupar el nombre
                # de la foto, para que la siguiente lectura completa de hoy la escriba.
                self._p.cerrar(self._p.final.with_name(self._p.final.name.replace(".csv.gz", ".parcial.csv.gz")))
        if self._c is not None:
            if completa and self._c.filas:
                self._c.cerrar()
            else:
                self._c.descartar()            # el catálogo del mes, solo de una lectura completa
        self._p = self._c = None


# ── Tradedoubler ─────────────────────────────────────────────────────────────────

def _td_campos(fields) -> dict:
    if isinstance(fields, dict):
        return {str(k): v for k, v in fields.items()}
    if isinstance(fields, list):
        return {str(f.get("name")): f.get("value") for f in fields if isinstance(f, dict)}
    return {}


def foto_td(fid: str, productos: list) -> None:
    """Foto de hoy de un feed TD (la llama td_cache.guardar tras cada descarga buena).

    Los precios de referencia tienen un nombre distinto en cada feed (PreviousPrice,
    previousPrice, strike_price, sale_price, sale price…), así que se guardan TODOS los
    campos con "price" en el nombre, tal cual vienen."""
    if not productos:
        return
    try:
        foto = Foto(f"td/{fid}",
                    ["pid", "ean", "precio", "disponibilidad", "precios_feed"],
                    ["pid", "ean", "titulo", "marca", "categoria", "url"])
        if not foto.activa:
            return
        for it in productos:
            try:
                of = (it.get("offers") or [{}])[0] or {}
                ph = of.get("priceHistory") or []
                precio = ((ph[0].get("price") or {}).get("value")) if ph else ""
                pid = of.get("sourceProductId") or of.get("id") or it.get("id") or ""
                ean = (it.get("identifiers") or {}).get("ean") or ""
                campos = _td_campos(it.get("fields"))
                precios = {k: v for k, v in campos.items() if "price" in k.lower() and v not in (None, "")}
                foto.precio([pid, ean, precio, of.get("availability") or "",
                             json.dumps(precios, ensure_ascii=False) if precios else ""])
                cats = it.get("categories") or []
                cat = " > ".join(str(c.get("name") or "") for c in cats if isinstance(c, dict))
                foto.ficha([pid, ean, (it.get("name") or "")[:300], it.get("brand") or "", cat[:200],
                            of.get("productUrl") or ""])
            except Exception:
                continue
        foto.cerrar(completa=True)
    except Exception as e:
        print(f"   ⚠️  archivo td/{fid}: {e}")


# ── price_history: exportar antes de podar ──────────────────────────────────────

def exportar_antes_de_podar(con: sqlite3.Connection, tiendas: list[str], antes_de: str) -> bool:
    """Antes de borrar de price_history las filas de `tiendas` con fecha < `antes_de`,
    se asegura de que cada uno de esos días está archivado. Si el día tiene foto
    completa del feed AWIN ya lo está (la foto lleva todo el catálogo); si no, se
    exportan sus filas de la BD. Devuelve False si algo falla: entonces NO se poda."""
    if not tiendas:
        return True
    ph = ",".join("?" * len(tiendas))
    try:
        fechas = [r[0] for r in con.execute(
            f"SELECT DISTINCT fecha FROM price_history WHERE tienda IN ({ph}) AND fecha < ? ORDER BY fecha",
            (*tiendas, antes_de),
        )]
        for fecha in fechas:
            if ruta_foto("awin", fecha).exists():
                continue
            destino = DIR / "price_history" / fecha[:7] / f"{fecha}.csv.gz"
            if destino.exists():
                continue
            esc = _Escritor(destino, ["tienda", "pid", "precio", "precio_original", "fecha"])
            try:
                for fila in con.execute(
                    f"SELECT tienda, asin, precio, precio_original, fecha FROM price_history "
                    f"WHERE tienda IN ({ph}) AND fecha = ? ORDER BY tienda, asin",
                    (*tiendas, fecha),
                ):
                    esc.fila(fila)
            except Exception:
                esc.descartar()
                raise
            if not esc.cerrar():
                return False
            print(f"   🗄️  Archivo price_history {fecha}: {esc.filas:,} filas guardadas antes de podar")
        return True
    except Exception as e:
        print(f"   ⚠️  archivo: no se pudo exportar price_history ({e}) — no se poda")
        return False


# ── Registro de publicaciones ───────────────────────────────────────────────────

_AHORA = "strftime('%Y-%m-%dT%H:%M:%f+00:00','now')"
_CAMPOS = "deal_id, ts, evento, precio, precio_original, descuento_pct, titulo, tienda, categoria, url_afiliado"


def asegurar_registro_publicaciones(con: sqlite3.Connection) -> None:
    """Crea `deal_eventos`, la columna `expirado_en` y los triggers que los rellenan.
    Idempotente: lo llaman al arrancar tanto el pipeline como la API."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS deal_eventos (
            id              INTEGER PRIMARY KEY,
            deal_id         TEXT NOT NULL,
            ts              TEXT NOT NULL,
            evento          TEXT NOT NULL,   -- publicado | precio | expirado | reactivado | borrado
            precio          REAL,
            precio_original REAL,
            descuento_pct   INTEGER,
            titulo          TEXT,
            tienda          TEXT,
            categoria       TEXT,
            url_afiliado    TEXT
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_deal_eventos_deal ON deal_eventos(deal_id, ts)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_deal_eventos_ts ON deal_eventos(ts)")
    cols = {r[1] for r in con.execute("PRAGMA table_info(deals_publicados)")}
    if "expirado_en" not in cols:
        con.execute("ALTER TABLE deals_publicados ADD COLUMN expirado_en TEXT")

    def _fila_new(ts: str, ev: str) -> str:
        return (f"NEW.deal_id, {ts}, {ev}, NEW.precio, NEW.precio_original, NEW.descuento_pct, "
                f"NEW.titulo, NEW.tienda, NEW.categoria, NEW.url_afiliado")

    v_pub = _fila_new("COALESCE(NEW.publicado_en, " + _AHORA + ")", "'publicado'")
    v_precio = _fila_new(_AHORA, "'precio'")
    v_exp = _fila_new(_AHORA, "CASE WHEN COALESCE(NEW.expirado, 0) != 0 THEN 'expirado' ELSE 'reactivado' END")
    con.execute(f"""
        CREATE TRIGGER IF NOT EXISTS trg_deal_publicado AFTER INSERT ON deals_publicados
        BEGIN
            INSERT INTO deal_eventos ({_CAMPOS}) VALUES ({v_pub});
        END
    """)
    con.execute(f"""
        CREATE TRIGGER IF NOT EXISTS trg_deal_precio AFTER UPDATE OF precio ON deals_publicados
        WHEN NEW.precio IS NOT OLD.precio
        BEGIN
            INSERT INTO deal_eventos ({_CAMPOS}) VALUES ({v_precio});
        END
    """)
    con.execute(f"""
        CREATE TRIGGER IF NOT EXISTS trg_deal_expirado AFTER UPDATE OF expirado ON deals_publicados
        WHEN COALESCE(NEW.expirado, 0) != COALESCE(OLD.expirado, 0)
        BEGIN
            INSERT INTO deal_eventos ({_CAMPOS}) VALUES ({v_exp});
            UPDATE deals_publicados
               SET expirado_en = CASE WHEN COALESCE(NEW.expirado, 0) != 0 THEN {_AHORA} ELSE NULL END
             WHERE deal_id = NEW.deal_id;
        END
    """)
    con.execute(f"""
        CREATE TRIGGER IF NOT EXISTS trg_deal_borrado AFTER DELETE ON deals_publicados
        BEGIN
            INSERT INTO deal_eventos ({_CAMPOS})
            VALUES (OLD.deal_id, {_AHORA}, 'borrado', OLD.precio, OLD.precio_original, OLD.descuento_pct,
                    OLD.titulo, OLD.tienda, OLD.categoria, OLD.url_afiliado);
        END
    """)
    # Primera vez: lo que ya hay publicado entra como su publicación (la fecha es la
    # de la última vez que se publicó; las anteriores se perdieron con el REPLACE).
    # El recuento va en el FROM para que se calcule una sola vez, y la sentencia entera
    # es atómica: si el pipeline y la API arrancan a la vez, solo uno la rellena.
    con.execute(f"""
        INSERT INTO deal_eventos ({_CAMPOS})
        SELECT d.deal_id, d.publicado_en, 'publicado', d.precio, d.precio_original, d.descuento_pct,
               d.titulo, d.tienda, d.categoria, d.url_afiliado
          FROM deals_publicados d, (SELECT COUNT(*) AS n FROM deal_eventos) e
         WHERE e.n = 0 AND d.publicado_en IS NOT NULL
    """)
