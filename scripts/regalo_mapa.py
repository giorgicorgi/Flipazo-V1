"""
scripts/regalo_mapa.py — Mapa de coherencia del asistente "¿Qué regalar?".

Cada ruta del cuestionario (ocasión → para quién → género → edad → gustos → presupuesto
→ estilo) tiene que acabar en una búsqueda coherente con lo contestado: a un bebé de
bautizo no se le propone un videojuego, a un padre unas zapatillas de mujer, ni a unos
novios una afeitadora. Este script lo comprueba TODO:

  1. Abre index.html en un navegador y llama a rgMapa(): el propio cuestionario enumera
     todas sus rutas con las preguntas que hace, el segmento y el cuerpo que mandaría.
  2. Web: el segmento de la web es el del servidor; los gustos y estilos que se ofrecen
     tienen sentido para ese segmento; las preguntas no chirrían (edad de "tu padre",
     "¿qué edad tiene?" a quien se compra a sí mismo, "¿es chico o chica?" a dos personas…).
  3. Servidor: cada combinación distinta pasa por _regalo_candidatos (sin IA, sin coste),
     sin gustos y con cada gusto ofrecido, y se buscan en lo que saldría productos que no
     encajan. Las alarmas son listas PROPIAS, independientes de las reglas de api.py: si
     usaran las mismas reglas, el control no demostraría nada.

Uso (en el servidor, con la base de datos de producción):
    cd /home/flipazo/app && venv/bin/python scripts/regalo_mapa.py [--rutas rutas.json]
        [--salida /tmp/regalo_mapa.json] [--top 30]
Sale con código 1 si encuentra incoherencias.
"""
import argparse
import collections
import json
import os
import re
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
os.chdir(APP)

# ── Lo que NUNCA debería salir, por segmento (listas propias del control) ──────────
_PANTALLAS = r"nintendo|switch 2|playstation|\bps[45]\b|xbox|videojuego|\bconsola\b|game key"
_ADULTO = (r"\bvinos?\b|cerveza|whisky|ginebra|vodka|licor|lencer|preservativ|perfume|eau de|"
           r"afeitadora|depiladora|maquillaje")
_CASA = r"cafetera|freidora|aspirador|plancha|sart[eé]n|\bolla\b|taladro|microondas|batidora"
_BEBE = r"\bbeb[eé]\b|\bmeses\b|fisher.?price|sonajero|chupete|biber[oó]n"
_EDAD_MAYOR = lambda n: rf"(?:\b(?:{n})\s*\+|a partir de (?:{n}) años|\+\s*(?:{n}) años)"
_VJ_ADULTO = (r"god of war|call of duty|rainbow six|grand theft|\bgta\b|resident evil|mortal kombat|"
              r"last of us|assassin|battlefield|\bdoom\b|elden ring|cyberpunk|red dead|hitman|far cry|"
              r"final fantasy|demon slayer|\bufc\b")
_RELOJ = r"\breloj|smartwatch|\bgps\b|puls[oó]metro"
ALARMAS = {
    "bebe":    [_PANTALLAS, _ADULTO, _CASA, _RELOJ, r"\blego\b(?!.*duplo)|port[aá]til|smartphone|tablet|monitor",
                _EDAD_MAYOR(r"[3-9]|1\d")],
    "peque":   [_PANTALLAS, _ADULTO, _CASA, _RELOJ, r"port[aá]til|smartphone|tablet|monitor|televisor",
                _EDAD_MAYOR(r"[6-9]|1\d"), r"\bmeses\b|reci[eé]n nacido"],
    "nino":    [_ADULTO, _CASA, _VJ_ADULTO, r"port[aá]til|smartphone|monitor|televisor|\bm[oó]vil\b",
                _EDAD_MAYOR(r"1[0-9]"), _BEBE],
    "preteen": [_ADULTO, _CASA, _VJ_ADULTO, r"port[aá]til|monitor|televisor|\bring\b|vigilancia|c[aá]mara exterior",
                _EDAD_MAYOR(r"1[4-9]"), _BEBE],
    "teen":    [r"\bvinos?\b|cerveza|whisky|ginebra|vodka|licor|lencer|preservativ", _CASA, _BEBE, _VJ_ADULTO],
    "adulto":  [_BEBE, r"para niñ[oa]s?\b|infantil|\bkids\b"],
    "mayor":   [_BEBE, r"para niñ[oa]s?\b|infantil|\bkids\b"],
    "dos":     [_BEBE, _PANTALLAS, r"\btalla\b|\bmujer\b|\bhombre\b|perfume|afeitadora|zapatilla|secador|gaming|"
                         r"\breloj|smartwatch|auricular(?!.*d[uú]o)"],
    "hogar":   [_BEBE, r"\btalla\b|zapatilla|camiseta|sudadera|perfume|afeitadora|juguete|\blego\b|"
                       r"videojuego|nintendo|playstation|\bmujer\b|\bhombre\b"],
}
GENERO_OPUESTO = {"hombre": r"\bmujer(?:es)?\b|\bwomen'?s?\b|\bvestido|\bfalda|tacones|maquillaje",
                  "mujer": r"\bhombres?\b|\bmen'?s?\b|\bbarba\b|afeitadora(?! corporal)|cortapelos|barbero"}
# Con gusto juguetes/juegos de mesa un adulto SÍ puede recibir cosas de niño (un LEGO)
JUEGA = {"juguetes", "juegosmesa"}

# Gustos que no se deberían ofrecer en cada segmento (preguntas de la web)
GUSTOS_FUERA = {
    "peque":   {"videojuegos", "tecnologia", "belleza", "cuidado", "moda", "zapatillas", "relojes",
                "cocina", "cafe", "bricolaje", "running", "padel", "fitness", "viajes"},
    "nino":    {"belleza", "cuidado", "cocina", "cafe", "bricolaje", "relojes", "fitness", "viajes"},
    "preteen": {"belleza", "cuidado", "cocina", "cafe", "bricolaje", "relojes", "fitness", "viajes"},
    "teen":    {"cocina", "cafe", "bricolaje", "jardin"},
    "dos":     {"moda", "zapatillas", "belleza", "cuidado", "relojes"},
    "hogar":   {"moda", "zapatillas", "belleza", "cuidado", "relojes", "videojuegos", "juguetes"},
}
ESTILOS = {
    "bebe": {"juguete", "papas", "recuerdo"},
    "peque": {"jugar", "aprender", "moverse", ""}, "nino": {"jugar", "aprender", "moverse", ""},
    "preteen": {"jugar", "aprender", "moverse", ""},
}
ESTILOS_ADULTO = {"practico", "original", "capricho", "util", ""}
EDAD_FIJA = {"padre", "madre", "abuelo", "abuela", "pareja_padre", "pareja_madre", "otro_padre",
             "otra_madre", "progenitor", "profe", "padres", "comulgante", "jubilado", "novios", "casa",
             "pareja_amigos"}


def rutas_desde_navegador() -> list:
    # En el servidor los navegadores de Playwright están instalados para el usuario flipazo
    # (el pipeline); como root se usan esos
    compartidos = Path("/home/flipazo/.cache/ms-playwright")
    if compartidos.is_dir() and not (Path.home() / ".cache/ms-playwright/chromium-1208").is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(compartidos))
    from playwright.sync_api import sync_playwright
    html = (APP / "index.html").read_text(encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        errores = []
        pg.on("pageerror", lambda e: errores.append(str(e)))
        # Solo interesa el cuestionario: se sirve el HTML local y se corta lo demás
        pg.route("https://www.flipazo.es/", lambda r: r.fulfill(status=200, body=html,
                                                               content_type="text/html; charset=utf-8"))
        pg.route(re.compile(r"^https://(?!www\.flipazo\.es/$).*"), lambda r: r.abort())
        pg.goto("https://www.flipazo.es/", wait_until="domcontentloaded")
        pg.wait_for_function("typeof window.rgMapa === 'function'", timeout=20000)
        rutas = pg.evaluate("rgMapa()")
        b.close()
    if errores:
        print("⚠️  errores de JavaScript al cargar la página:", errores[:3])
    return rutas


def comprobar_web(rutas: list, api) -> list:
    problemas = []
    for r in rutas:
        c, seg = r["cuerpo"], r["segmento"]
        b = api.RegaloBody(**c)
        emin, emax = api._regalo_edades(b)
        seg_srv = api._regalo_segmento(b.ocasion, b.para, b.plural, emin, emax)
        donde = " → ".join(r["ruta"])
        if seg != seg_srv:
            problemas.append(f"segmento web {seg} ≠ servidor {seg_srv}: {donde}")
        pregs = {q["id"]: q for q in r["preguntas"]}
        if "gustos" in pregs:
            if seg == "bebe":
                problemas.append(f"a un bebé se le preguntan gustos: {donde}")
            fuera = {o[0] for o in pregs["gustos"]["ops"]} & GUSTOS_FUERA.get(seg, set())
            if fuera:
                problemas.append(f"gustos que no pegan con «{seg}» {sorted(fuera)}: {donde}")
        if "estilo" in pregs:
            estilos = {o[0] for o in pregs["estilo"]["ops"]}
            if not estilos <= ESTILOS.get(seg, ESTILOS_ADULTO):
                problemas.append(f"estilos {sorted(estilos)} en «{seg}»: {donde}")
        if "edad" in pregs and c["para"] in EDAD_FIJA:
            problemas.append(f"pregunta la edad de quien ya se sabe ({c['para']}): {donde}")
        if c["para"] == "yo" and any(re.search(r"\btiene\b|\ble gusta\b", q["q"]) for q in r["preguntas"]):
            problemas.append(f"no habla de tú a quien se regala a sí mismo: {donde}")
        if c["plural"] and "genero" in pregs:
            problemas.append(f"pregunta chico o chica a un regalo para dos: {donde}")
        if c["edad"] and "edad" in pregs:
            r0 = re.match(r"(\d+)", c["edad"])
            if c["para"] in ("abuelo", "abuela") and r0 and int(r0.group(1)) < 40:
                problemas.append(f"edad imposible para {c['para']} ({c['edad']}): {donde}")
    return problemas


# Excepciones de las alarmas: juguetes que imitan algo de adulto ("VTech Portátil 2 en 1,
# Ordenador infantil") y la lista de juegos para adultos solo cuando ES un videojuego
# (una figura Funko de Demon Slayer no es el juego)
_JUGUETE = re.compile(r"infantil|vtech|juguete|para niñ|kids", re.I)
_ES_JUEGO = re.compile(r"nintendo|switch|playstation|\bps[45]\b|xbox|videojuego|game key", re.I)


def alarma(seg: str, titulo: str, gustos: list, genero: str, plural: bool) -> str | None:
    if seg in ("adulto", "mayor") and JUEGA & set(gustos):
        reglas = ALARMAS[seg][:1]           # con juguetes pedidos, solo vigila lo de bebé
    else:
        reglas = ALARMAS.get(seg, [])
    for rx in reglas:
        m = re.search(rx, titulo, re.I)
        if not m:
            continue
        if rx == _VJ_ADULTO and not _ES_JUEGO.search(titulo):
            continue
        if seg in ("nino", "preteen") and _JUGUETE.search(titulo) and re.search(r"port[aá]til|tablet|m[oó]vil|monitor", m.group(0), re.I):
            continue
        return m.group(0)
    if genero in GENERO_OPUESTO and not plural and seg not in ("dos", "hogar") and not re.search("unisex", titulo, re.I):
        m = re.search(GENERO_OPUESTO[genero], titulo, re.I)
        if m and not re.search(r"\b(?:mujer|hombre)\b.*\b(?:mujer|hombre)\b", titulo, re.I):
            return f"género: {m.group(0)}"
    return None


def comprobar_busquedas(rutas: list, api, top: int) -> dict:
    filas = api._regalo_filas(0, 3000)
    firmas = {}
    for r in rutas:
        c = dict(r["cuerpo"])
        pregs = {q["id"]: q for q in r["preguntas"]}
        ofrecidos = [o[0] for o in pregs["gustos"]["ops"]] if "gustos" in pregs else []
        clave = (r["segmento"], c["ocasion"] if c["ocasion"] in ("boda", "casa", "nacimiento", "bautizo") else "",
                 c["para"].startswith("bebe"), c["plural"], c["edad"], c["genero"], c["estilo"])
        firmas.setdefault(clave, (c, set()))[1].update(ofrecidos)
    por_seg = collections.defaultdict(lambda: {"busquedas": 0, "alarmas": 0, "ejemplos": [],
                                               "candidatos": [], "vacias": 0})
    t0 = time.time()
    for (seg, *_), (c, ofrecidos) in firmas.items():
        for gustos in [[]] + [[g] for g in sorted(ofrecidos)]:
            b = api.RegaloBody(**{**c, "gustos": gustos})
            cands = api._regalo_candidatos(b, filas)
            d = por_seg[seg]
            d["busquedas"] += 1
            d["candidatos"].append(len(cands))
            if len(cands) < 4:
                d["vacias"] += 1
            for x in cands[:top]:
                a = alarma(seg, x["titulo"] or "", gustos, c["genero"], c["plural"])
                if a:
                    d["alarmas"] += 1
                    if len(d["ejemplos"]) < 12:
                        d["ejemplos"].append({"alarma": a, "producto": (x["titulo"] or "")[:90],
                                              "tienda": x["tienda"], "edad": c["edad"], "genero": c["genero"],
                                              "estilo": c["estilo"], "gustos": gustos, "ocasion": c["ocasion"]})
    for d in por_seg.values():
        n = d.pop("candidatos")
        d["candidatos_media"] = round(sum(n) / len(n), 1) if n else 0
        d["candidatos_min"] = min(n) if n else 0
    print(f"   {sum(d['busquedas'] for d in por_seg.values())} búsquedas en {time.time() - t0:.0f} s "
          f"({len(firmas)} combinaciones distintas)")
    return dict(por_seg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rutas", help="rutas.json ya generado (si no, se abre el navegador)")
    ap.add_argument("--salida", default="/tmp/regalo_mapa.json")
    ap.add_argument("--top", type=int, default=30, help="candidatos revisados por búsqueda")
    a = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv(APP / ".env")
    import api
    rutas = json.loads(Path(a.rutas).read_text()) if a.rutas else rutas_desde_navegador()
    print(f"🗺️  {len(rutas)} rutas del cuestionario · por segmento: "
          f"{dict(collections.Counter(r['segmento'] for r in rutas))}")
    web = comprobar_web(rutas, api)
    print(f"🧭 Web: {len(web)} incoherencias en las preguntas")
    for p in web[:25]:
        print("   ·", p)
    print("🔎 Buscador (sin IA):")
    busq = comprobar_busquedas(rutas, api, a.top)
    total = 0
    for seg, d in sorted(busq.items()):
        total += d["alarmas"]
        print(f"   {seg:8s} {d['busquedas']:5d} búsquedas · candidatos media {d['candidatos_media']:5.1f} "
              f"(mín {d['candidatos_min']}, {d['vacias']} con menos de 4) · alarmas {d['alarmas']}")
        for ej in d["ejemplos"][:6]:
            print(f"            ✗ «{ej['alarma']}» en {ej['producto']} [{ej['tienda']}] "
                  f"(edad {ej['edad']}, {ej['genero'] or '-'}, estilo {ej['estilo'] or '-'}, gustos {ej['gustos']})")
    Path(a.salida).write_text(json.dumps({"rutas": rutas, "web": web, "busquedas": busq},
                                         ensure_ascii=False))
    print(f"📄 Informe: {a.salida}")
    sys.exit(1 if (web or total) else 0)


if __name__ == "__main__":
    main()
