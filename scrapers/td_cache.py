"""
scrapers/td_cache.py — Copia en disco de los feeds de Tradedoubler, compartida.

El pipeline (flipazo.service) y el verificador de precios (api.py, flipazo-api.service)
descargaban CADA uno los mismos feeds productsUnlimited: el doble de peticiones contra
el límite de Tradedoubler. El 3-dic-2026 el feed de Desigual estuvo más de 10 h en 429
para los dos procesos. Ahora quien descarga un feed lo deja aquí (gzip, ~10× más
pequeño) y el otro lo reutiliza si es reciente.

    guardar(fid, productos)        tras una descarga buena
    leer(fid, max_horas) -> (productos, edad_horas) | (None, None)

Los dos servicios corren con usuarios distintos (flipazo y root): el directorio es de
flipazo y cada fichero se escribe aparte y se renombra (atómico), con permisos de
lectura para todos. Un fichero a medio escribir nunca se lee.
"""
import gzip
import json
import os
import tempfile
import time
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "cache" / "td"


def _ruta(fid: str) -> Path:
    return DIR / f"{fid}.json.gz"


def guardar(fid: str, productos: list) -> None:
    if not productos:
        return                     # un feed vacío es un fallo, nunca una copia válida
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=DIR, prefix=f".{fid}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", compresslevel=3) as gz:
            gz.write(json.dumps({"products": productos}, ensure_ascii=False).encode("utf-8"))
        os.chmod(tmp, 0o664)
        os.replace(tmp, _ruta(fid))
        # Esta copia se pisa en cada descarga; la foto diaria (scrapers/archivo.py) no
        try:
            from scrapers import archivo
            archivo.foto_td(fid, productos)
        except Exception as e:
            print(f"   ⚠️  td_cache: archivo fid={fid}: {e}")
    except Exception as e:
        print(f"   ⚠️  td_cache: no se pudo guardar fid={fid}: {e}")
        try:
            os.unlink(tmp)
        except Exception:
            pass


def edad_horas(fid: str) -> float | None:
    try:
        return (time.time() - _ruta(fid).stat().st_mtime) / 3600
    except OSError:
        return None


def leer(fid: str, max_horas: float):
    """(productos, edad_en_horas) si hay una copia de menos de max_horas; si no, (None, None)."""
    edad = edad_horas(fid)
    if edad is None or edad > max_horas:
        return None, None
    try:
        with gzip.open(_ruta(fid), "rb") as gz:
            productos = json.loads(gz.read().decode("utf-8")).get("products") or []
        return (productos, edad) if productos else (None, None)
    except Exception as e:
        print(f"   ⚠️  td_cache: copia ilegible fid={fid}: {e}")
        return None, None
