"""
scrapers/vigilados.py — "En su precio mínimo": productos muy vendidos que vigilamos a diario.

Es un producto DISTINTO de los chollos: aquí no se exige el −40% (esa regla sigue
intacta para las ofertas). Se vigila el precio de ~100 productos que la gente busca de
verdad (AirPods, iPad, Dyson, PS5…) y se avisa cuando están en el precio más bajo que
hemos visto. Nunca se presentan como "chollo −X%".

Cómo se elige la lista: MediaMarkt publica en su feed el nº de reseñas de cada producto;
el 30-nov-2026 se sacó el top por reseñas (un modelo por familia, tope por categoría)
y se completó a mano con lo que más se busca. Cada producto es una REGEX sobre el título
del feed de MediaMarkt que fija modelo y capacidad; los colores cuentan como el mismo
producto y se guarda el precio más bajo de entre ellos.

De dónde salen los precios (fase 1):
  · MediaMarkt — feed TD fid=24915, que ya bajamos a diario. Por título (regex).
  · PCBox      — feed TD fid=50247 (modo historial). Por EAN: los EAN se aprenden de
                 MediaMarkt (tabla vigilados_ean), así se cruza la misma referencia.
Fase 2: El Corte Inglés (añadir la columna ean al feed AWIN) y Amazon (por ASIN).
"""

import os
import re
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "flipazo_deals.db")

# (slug, nombre para mostrar, categoría, regex sobre el título de MediaMarkt)
LISTA = [
    # ── Móviles ──
    ("iphone-17-256gb",          "Apple iPhone 17 (256 GB)",               "moviles",  r"^Apple iPhone 17, .*\b256 ?GB"),
    ("iphone-17-pro-256gb",      "Apple iPhone 17 Pro (256 GB)",           "moviles",  r"^Apple iPhone 17 Pro, .*\b256 ?GB"),
    ("iphone-17e-256gb",         "Apple iPhone 17e (256 GB)",              "moviles",  r"^Apple iPhone 17e, .*\b256 ?GB"),
    ("iphone-16e-128gb",         "Apple iPhone 16e (128 GB)",              "moviles",  r"^Apple iPhone 16e, .*\b128 ?GB"),
    ("galaxy-s26-ultra-256gb",   "Samsung Galaxy S26 Ultra (256 GB)",      "moviles",  r"^Samsung Galaxy S26 Ultra, .*\b256 ?GB"),
    ("galaxy-s26-256gb",         "Samsung Galaxy S26 (256 GB)",            "moviles",  r"^Samsung Galaxy S26, .*\b256 ?GB"),
    ("galaxy-s26-fe-256gb",      "Samsung Galaxy S26 FE (256 GB)",         "moviles",  r"^Samsung Galaxy S26 FE, .*\b256 ?GB"),
    ("galaxy-s25-128gb",         "Samsung Galaxy S25 (128 GB)",            "moviles",  r"^Samsung Galaxy S25, .*\b128 ?GB"),
    ("galaxy-a57-256gb",         "Samsung Galaxy A57 (256 GB)",            "moviles",  r"^Samsung Galaxy A57, .*\b256 ?GB"),
    ("galaxy-a17-5g-256gb",      "Samsung Galaxy A17 5G (256 GB)",         "moviles",  r"^Samsung Galaxy A17 5G, .*\b256 ?GB"),
    ("galaxy-z-flip8-512gb",     "Samsung Galaxy Z Flip8 (512 GB)",        "moviles",  r"^Samsung Galaxy Z Flip8, .*\b512 ?GB"),
    ("galaxy-z-fold8-256gb",     "Samsung Galaxy Z Fold8 (256 GB)",        "moviles",  r"^Samsung Galaxy Z Fold8, .*\b256 ?GB"),
    ("pixel-10a-128gb",          "Google Pixel 10a (128 GB)",              "moviles",  r"^Google Pixel 10a, .*\b128 ?GB"),
    ("redmi-note-15-pro-256gb",  "Xiaomi Redmi Note 15 Pro 5G (256 GB)",   "moviles",  r"^Xiaomi Redmi Note 15 Pro 5G, .*\b256 ?GB"),
    # ── Tablets y lectores ──
    ("ipad-11-128gb",            "Apple iPad 11.ª gen (128 GB, Wi-Fi)",    "tablets",  r"Apple iPad \(11.{0,4}gen\), 128 ?GB, [^,]+, WiFi,"),
    ("ipad-air-2026-128gb",      "Apple iPad Air 2026 (128 GB, Wi-Fi)",    "tablets",  r"^Apple iPad Air \(2026\), 128 ?GB, [^,]+, 11\" Liquid Retina, WIFI,"),
    ("ipad-mini-2026-128gb",     "Apple iPad mini 2026 (128 GB, Wi-Fi)",   "tablets",  r"Apple iPad mini \(2026\), 128 ?GB, .*\bWIFI, Chip"),
    ("galaxy-tab-s10-fe",        "Samsung Galaxy Tab S10 FE (128 GB)",     "tablets",  r"Galaxy Tab S10 FE, .*\b128 ?GB"),
    ("galaxy-tab-s11",           "Samsung Galaxy Tab S11 (128 GB)",        "tablets",  r"Galaxy Tab S11, .*\b128 ?GB"),
    ("galaxy-tab-a11-plus",      "Samsung Galaxy Tab A11+ (128 GB)",       "tablets",  r"Galaxy Tab A11\+ .*\b128 ?GB"),
    ("redmi-pad-2",              "Xiaomi Redmi Pad 2 (128 GB)",            "tablets",  r"Redmi Pad 2, WI-FI, .*\b128 ?GB"),
    ("kindle-paperwhite",        "Kindle Paperwhite (16 GB)",              "tablets",  r"Kindle Paperwhite, 7\", 16 GB.*Con publicidad"),
    ("apple-pencil-pro",         "Apple Pencil Pro",                       "tablets",  r"^Apple Pencil Pro"),
    # ── Audio ──
    ("airpods-pro-3",            "Apple AirPods Pro 3",                    "audio",    r"^Apple AirPods Pro 3"),
    ("airpods-5",                "Apple AirPods 5 (cancelación de ruido)", "audio",    r"^Apple AirPods 5 \(2026\), Cancelaci"),
    ("airpods-max-2",            "Apple AirPods Max 2",                    "audio",    r"^Apple AirPods Max 2"),
    ("sony-wh-1000xm5",          "Sony WH-1000XM5",                        "audio",    r"Sony WH-1000XM5"),
    ("sony-wh-1000xm6",          "Sony WH-1000XM6",                        "audio",    r"Sony WH-1000XM6"),
    ("sony-wh-ch720n",           "Sony WH-CH720N",                         "audio",    r"Sony WH-CH720N"),
    ("galaxy-buds4-pro",         "Samsung Galaxy Buds4 Pro",               "audio",    r"Galaxy Buds4 Pro"),
    ("galaxy-buds4",             "Samsung Galaxy Buds4",                   "audio",    r"Galaxy Buds4,"),
    ("bose-quietcomfort",        "Bose QuietComfort Headphones",           "audio",    r"Bose QuietComfort Headphones"),
    ("marshall-major-iv",        "Marshall Major IV",                      "audio",    r"Marshall Major IV"),
    ("jbl-flip-7",               "JBL Flip 7",                             "audio",    r"JBL Flip 7"),
    ("jbl-charge-6",             "JBL Charge 6",                           "audio",    r"JBL Charge 6"),
    ("bose-soundlink-flex-2",    "Bose SoundLink Flex II",                 "audio",    r"Bose SoundLink Flex II"),
    ("marshall-emberton-3",      "Marshall Emberton III",                  "audio",    r"Marshall EMBERTON III"),
    ("echo-dot-5",               "Amazon Echo Dot (5.ª gen)",              "audio",    r"Echo Dot \(5"),
    ("sonos-era-100",            "Sonos Era 100",                          "audio",    r"Sonos Era 100"),
    ("sonos-beam-2",             "Sonos Beam (Gen 2)",                     "audio",    r"Sonos Beam Gen 2"),
    # ── Relojes ──
    ("galaxy-watch9-44mm",       "Samsung Galaxy Watch9 (44 mm, BT)",      "relojes",  r"Galaxy Watch9 BT 44 ?mm"),
    ("galaxy-watch8-44mm",       "Samsung Galaxy Watch8 (44 mm, BT)",      "relojes",  r"Galaxy Watch8 BT 44 ?mm"),
    ("galaxy-watch-ultra-2",     "Samsung Galaxy Watch Ultra 2",           "relojes",  r"Galaxy Watch Ultra 2"),
    ("garmin-forerunner-165",    "Garmin Forerunner 165 Music",            "relojes",  r"Forerunner® 165 Music"),
    ("garmin-fenix-8",           "Garmin Fēnix 8",                         "relojes",  r"Garmin F[eé]nix® 8"),
    ("xiaomi-smart-band-10",     "Xiaomi Smart Band 10",                   "relojes",  r"Xiaomi Smart Band 10,"),
    # ── Consolas y gaming ──
    ("nintendo-switch-2",        "Nintendo Switch 2",                      "gaming",   r"^Consola - Nintendo Switch 2, "),
    ("nintendo-switch-oled",     "Nintendo Switch OLED",                   "gaming",   r"^Consola - Nintendo Switch OLED"),
    ("nintendo-switch-lite",     "Nintendo Switch Lite",                   "gaming",   r"^Consola - Nintendo Switch Lite"),
    ("ps5-slim-digital",         "PlayStation 5 Slim Digital",             "gaming",   r"PS5 Slim Digital"),
    ("dualsense-v2",             "Mando DualSense V2",                     "gaming",   r"Dualsense V2"),
    ("meta-quest-3s-128gb",      "Meta Quest 3S (128 GB)",                 "gaming",   r"Meta Quest 3s, 128"),
    ("meta-quest-3-512gb",       "Meta Quest 3 (512 GB)",                  "gaming",   r"Meta Quest 3, 512"),
    ("mario-kart-world",         "Mario Kart World (Switch 2)",            "gaming",   r"^Nintendo Switch 2 Mario Kart World$"),
    ("lg-ultragear-27g411a",     "Monitor LG UltraGear 27\" 144 Hz",       "gaming",   r"LG 27G411A"),
    # ── TV y sonido ──
    ("lg-oled-c5-65",            "LG OLED evo C5 65\"",                    "tv",       r"LG OLED65C5\d"),
    ("lg-oled-b6-55",            "LG OLED B6 55\"",                        "tv",       r"LG OLED55B6"),
    ("lg-oled-c6-55",            "LG OLED evo C6 55\"",                    "tv",       r"LG OLED55C6"),
    ("samsung-oled-s95h-55",     "Samsung OLED S95H 55\"",                 "tv",       r"TQ55S95H"),
    ("lg-qned86-55",             "LG QNED86 Mini LED 55\"",                "tv",       r"LG 55QNED86B6B"),
    ("lg-nu850-55",              "LG NU850 4K 55\"",                       "tv",       r"LG 55NU850B6LA"),
    ("tcl-c7l-55",               "TCL C7L Mini LED 55\"",                  "tv",       r"TCL 55C7L"),
    ("xiaomi-a-pro-55",          "Xiaomi TV A Pro 55\"",                   "tv",       r"Xiaomi 55 A PRO"),
    ("fire-tv-stick-4k-max",     "Fire TV Stick 4K Max",                   "tv",       r"Fire TV Stick 4K Max"),
    ("fire-tv-stick-4k-select",  "Fire TV Stick 4K Select",                "tv",       r"Fire TV Stick 4K Select"),
    ("lg-s70ty",                 "Barra de sonido LG S70TY",               "tv",       r"LG S70TY"),
    # ── Limpieza ──
    ("dyson-v8-absolute",        "Dyson V8 Absolute",                      "limpieza", r"Dyson V8™ Absolute"),
    ("dyson-v12-detect-slim",    "Dyson V12 Detect Slim Absolute",         "limpieza", r"Dyson V12 Detect™ Slim Absolute"),
    ("dyson-v15-detect",         "Dyson V15 Detect Absolute",              "limpieza", r"Dyson V15 Detect™ Absolute"),
    ("dyson-v16-piston",         "Dyson V16 Piston Animal",                "limpieza", r"Dyson V16 Piston Animal™,"),
    ("shark-powerdetect",        "Shark PowerDetect IP3251",               "limpieza", r"Shark PowerDetect IP3251"),
    ("dreame-d10-plus-gen2",     "Robot Dreame D10 Plus Gen 2",            "limpieza", r"Dreame D10 Plus Gen 2"),
    # ── Cocina ──
    ("ninja-flexdrawer-af500",   "Freidora Ninja FlexDrawer AF500",        "cocina",   r"Ninja FlexDrawer 7 en 1 AF500EU"),
    ("ninja-sl400",              "Freidora Ninja SL400 doble cesta",       "cocina",   r"Ninja SL400EU"),
    ("ninja-max-pro-af180",      "Freidora Ninja Max Pro AF180",           "cocina",   r"Ninja Max Pro AF180EU"),
    ("cosori-dual-blaze",        "Freidora Cosori Dual Blaze TwinFry",     "cocina",   r"Cosori Dual Blaze Twinfry"),
    ("ninja-creami-deluxe",      "Ninja CREAMi Deluxe",                    "cocina",   r"CREAMi Deluxe"),
    ("ninja-slushi",             "Ninja SLUSHi",                           "cocina",   r"Ninja SLUSHi"),
    ("philips-ep2225",           "Cafetera Philips Serie 2200 EP2225",     "cocina",   r"Philips EP2225"),
    ("delonghi-magnifica-s",     "Cafetera De'Longhi Magnifica S",         "cocina",   r"Magnifica S ECAM22\.113"),
    ("delonghi-rivelia",         "Cafetera De'Longhi Rivelia",             "cocina",   r"Rivelia EXAM440\.55"),
    ("delonghi-dedica",          "Cafetera De'Longhi Dedica EC685",        "cocina",   r"Dedica EC685"),
    ("nespresso-vertuo-pop",     "Nespresso Vertuo Pop",                   "cocina",   r"Vertuo Pop"),
    ("nespresso-inissia",        "Nespresso Inissia",                      "cocina",   r"Inissia EN80"),
    ("philips-baristina",        "Philips Baristina",                      "cocina",   r"Baristina BAR300"),
    ("kitchenaid-artisan",       "KitchenAid Artisan 5KSM125",             "cocina",   r"KitchenAid Artisan 5KSM125"),
    ("ninja-bn750",              "Batidora Ninja BN750",                   "cocina",   r"Ninja BN750EU"),
    # ── Cuidado personal ──
    ("dyson-airwrap-id",         "Dyson Airwrap i.d.",                     "cuidado",  r"Dyson Airwrap i\.d\.™, Bluetooth®, Moldea y Seca"),
    ("dyson-airstrait",          "Dyson Airstrait",                        "cuidado",  r"Dyson Airstrait"),
    ("dyson-supersonic",         "Dyson Supersonic HD07",                  "cuidado",  r"Dyson Supersonic™ HD07"),
    ("philips-oneblade-pro",     "Philips OneBlade Pro QP6542",            "cuidado",  r"OneBlade Pro QP6542"),
    ("philips-s5000",            "Afeitadora Philips S5000",               "cuidado",  r"Philips S5000 S5889"),
    ("philips-series-8000",      "Afeitadora Philips Series 8000",         "cuidado",  r"S8830/54"),
    ("braun-series-9-pro",       "Afeitadora Braun Series 9 PRO+",         "cuidado",  r"Braun Series 9 PRO\+ Eléctrica 9675CC"),
    ("philips-lumea-s7000",      "Depiladora Philips Lumea S7000",         "cuidado",  r"Lumea S7000 BRI923"),
    ("oral-b-io6s",              "Cepillo Oral-B iO 6S",                   "cuidado",  r"Oral-B iO 6S, 5 modos"),
    ("sonicare-9000",            "Cepillo Philips Sonicare 9000",          "cuidado",  r"Sonicare 9000 HX9913"),
    ("philips-hc5721",           "Cortapelos Philips Series 5000",         "cuidado",  r"HC5721/15"),
    # ── Foto ──
    ("instax-mini-12",           "Fujifilm Instax Mini 12",                "foto",     r"Instax Mini 12,"),
    ("dji-osmo-pocket-3",        "DJI Osmo Pocket 3",                      "foto",     r"DJI Osmo Pocket 3, 4K"),
    ("gopro-hero-13",            "GoPro HERO13 Black",                     "foto",     r"GoPro Hero 13 Black"),
    ("airtag-pack-4",            "Apple AirTag (pack de 4)",               "foto",     r"AirTag \(2\.ª generación\).*4 unidades"),
    # ── Añadidos el 9-dic-2026: superventas de MediaMarkt (its_bestSeller) y lo más reseñado
    #    que también venden Carrefour o TodoConsolas ──
    ("galaxy-s26-ultra-512gb",   "Samsung Galaxy S26 Ultra (512 GB)",      "moviles",  r"^Samsung Galaxy S26 Ultra, .*\b512 ?GB"),
    ("galaxy-s26-plus-256gb",    "Samsung Galaxy S26+ (256 GB)",           "moviles",  r"^Samsung Galaxy S26\+, .*\b256 ?GB"),
    ("galaxy-z-flip8-256gb",     "Samsung Galaxy Z Flip8 (256 GB)",        "moviles",  r"^Samsung Galaxy Z Flip8, .*\b256 ?GB"),
    ("galaxy-z-fold8-ultra-256gb", "Samsung Galaxy Z Fold8 Ultra (256 GB)", "moviles", r"^Samsung Galaxy Z Fold8 Ultra, .*\b256 ?GB"),
    ("galaxy-a27-5g-128gb",      "Samsung Galaxy A27 5G (128 GB)",         "moviles",  r"^Samsung Galaxy A27 5G, .*\b128 ?GB"),
    ("pixel-10a-256gb",          "Google Pixel 10a (256 GB)",              "moviles",  r"^Google Pixel 10a, .*\b256 ?GB"),
    ("iphone-16-128gb",          "Apple iPhone 16 (128 GB)",               "moviles",  r"^Apple iPhone 16, .*\b128 ?GB"),
    ("iphone-18-pro-256gb",      "Apple iPhone 18 Pro (256 GB)",           "moviles",  r"^Apple iPhone 18 Pro, .*\b256 ?GB"),
    ("apple-pencil-usb-c",       "Apple Pencil (USB-C)",                   "tablets",  r"^Apple Pencil - USB-C"),
    ("galaxy-buds3-fe",          "Samsung Galaxy Buds3 FE",                "audio",    r"^(?!REACONDICIONADO).*Galaxy Buds3 FE"),
    ("jbl-live-780nc",           "JBL Live 780NC",                         "audio",    r"^(?!REACONDICIONADO).*JBL\s+Live\s+780\s?NC"),
    ("jbl-grip",                 "JBL Grip",                               "audio",    r"^(?!REACONDICIONADO).*JBL Grip\b"),
    ("galaxy-watch8-lte-44mm",   "Samsung Galaxy Watch8 (44 mm, LTE)",     "relojes",  r"^(?!REACONDICIONADO).*Galaxy Watch8 LTE 44 ?mm"),
    ("playstation-portal",       "PlayStation Portal",                     "gaming",   r"^(?!REACONDICIONADO).*Sony PlayStation Portal"),
    ("ps5-unidad-disco",         "Unidad de disco para PS5 Digital",       "gaming",   r"^Accesorio PS5 - Sony Unidad de disco"),
    ("dualsense-edge",           "Mando DualSense Edge",                   "gaming",   r"^(?!REACONDICIONADO).*DualSense Edge"),
    ("switch-2-mando-pro",       "Mando Pro de Nintendo Switch 2",         "gaming",   r"^Mando Nintendo Switch 2 - Pro"),
    ("xbox-elite-series-2",      "Mando Xbox Elite Series 2",              "gaming",   r"^(?!REACONDICIONADO).*Elite Series 2"),
    ("gta-6-ps5",                "Grand Theft Auto VI (PS5)",              "gaming",   r"^PS5 Grand Theft Auto VI"),
    ("ea-fc-27-ps5",             "EA Sports FC 27 (PS5)",                  "gaming",   r"^PS5 EA SPORTS FC™ 27"),
    ("zelda-ocarina-switch-2",   "Zelda: Ocarina of Time (Switch 2)",      "gaming",   r"^Nintendo Switch 2 The Legend of Zelda: Ocarina"),
    ("donkey-kong-bananza",      "Donkey Kong Bananza (Switch 2)",         "gaming",   r"^Nintendo Switch 2 Donkey Kong Bananza"),
    ("pokemon-pokopia",          "Pokémon Pokopia (Switch 2)",             "gaming",   r"^Nintendo Switch 2 Pokémon Pokopia"),
    ("metroid-prime-4",          "Metroid Prime 4: Beyond (Switch 2)",     "gaming",   r"^Nintendo Switch 2 Metroid Prime 4"),
    ("resident-evil-requiem-ps5", "Resident Evil Requiem (PS5)",           "gaming",   r"^PS5 Resident Evil: Requiem"),
    ("lg-oled65c65la",           "LG OLED evo 65\" OLED65C65LA",           "tv",       r"^(?!REACONDICIONADO).*OLED65C65LA"),
    ("lg-oled65b56la",           "LG OLED 65\" OLED65B56LA",               "tv",       r"^(?!REACONDICIONADO).*OLED65B56LA"),
    ("lg-oled48b6elc",           "LG OLED 48\" OLED48B6ELC",               "tv",       r"^(?!REACONDICIONADO).*OLED48B6ELC"),
    ("xiaomi-32-f-pro",          "Xiaomi TV F Pro 32\"",                   "tv",       r"^(?!REACONDICIONADO).*Xiaomi 32 F PRO"),
    ("cecotec-duoheat-8000",     "Freidora Cecotec Cecofry&Grill Duoheat 8000", "cocina", r"^Freidora de aire - Cecotec Cecofry&Grill Duoheat 8000"),
    ("oral-b-io3s",              "Cepillo Oral-B iO 3S",                   "cuidado",  r"^(?!REACONDICIONADO).*Oral-B iO 3S"),
]

# Nada de accesorios aunque el título nombre al producto ("Funda para iPhone 17…")
_NO = re.compile(r"funda|correa|protector|reacondicionad|carcasa|\bcable\b|soporte|recambio|"
                 r"cristal templado|estuche para", re.I)
_RX = [(slug, re.compile(rx, re.I)) for slug, _n, _c, rx in LISTA]
_NOMBRES = {slug: n for slug, n, _c, _rx in LISTA}
_PATRONES = {slug: rx for slug, _n, _c, rx in LISTA}

# Packs con juego o suscripción (9-dic-2026): MediaMarkt vende «Switch 2 + Sports Resort +
# 3 meses NSO» al mismo precio que la consola sola y salía uno u otro según el día, mientras
# Amazon vigilaba la consola sola (y Carrefour, por el EAN aprendido, el pack de la Lite con
# Tomodachi Life). Cada tienda tiene que vigilar EL MISMO producto: los packs, fuera.
# Ojo: «juego» suelto o «Game Key Card» NO son pack: es el formato del propio juego (Pokopia,
# Metroid). El pack se reconoce por el «+ Juego», «+ 3 meses NSO», «con … 30 días NSO».
_PACK = re.compile(r"\+\s*(?:juego|\d+\s*(?:meses|d[ií]as)|suscr|nso\b|tomodachi|mario|pok[eé]mon|elden|zelda)|"
                   r"suscripci[oó]n|suscr\.|\b\d+\s*(?:meses|d[ií]as)\b.{0,12}\b(?:nso|online)\b|"
                   r"\bpack\b|\bbundle\b", re.I)


def _es_pack(titulo: str, slug: str) -> bool:
    return bool(_PACK.search(titulo or "")) and not _PACK.search(_NOMBRES.get(slug, ""))


def _init(con):
    con.execute("""CREATE TABLE IF NOT EXISTS vigilados_precios (
        slug TEXT NOT NULL, tienda TEXT NOT NULL, fecha TEXT NOT NULL,
        precio REAL NOT NULL, url TEXT, titulo TEXT, imagen TEXT,
        PRIMARY KEY (slug, tienda, fecha))""")
    con.execute("""CREATE TABLE IF NOT EXISTS vigilados_ean (
        slug TEXT NOT NULL, ean TEXT NOT NULL, PRIMARY KEY (slug, ean))""")


def _precio(item) -> float:
    try:
        off = (item.get("offers") or [{}])[0]
        ph = off.get("priceHistory") or []
        v = (ph[0].get("price") or {}).get("value") if ph else (off.get("price") or {}).get("value")
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError, IndexError):
        return 0.0


def _ean(item) -> str:
    e = ((item.get("identifiers") or {}).get("ean") or "").strip()
    if not e:
        for f in item.get("fields") or []:
            if (f.get("name") or "").lower() in ("gtin", "ean"):
                e = str(f.get("value") or "").strip()
    return e.lstrip("0")


def _guardar(mejor: dict, tienda: str, eans: list | None = None) -> int:
    """mejor = {slug: (precio, url, titulo, imagen)} → una fila por producto y día."""
    if not mejor:
        return 0
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with sqlite3.connect(DB_PATH) as con:
        _init(con)
        con.executemany(
            "INSERT OR REPLACE INTO vigilados_precios (slug, tienda, fecha, precio, url, titulo, imagen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(s, tienda, hoy, p, u, t, i) for s, (p, u, t, i) in mejor.items()])
        if eans:
            con.executemany("INSERT OR IGNORE INTO vigilados_ean (slug, ean) VALUES (?, ?)", eans)
    return len(mejor)


def registrar_mediamarkt(raw: list) -> int:
    """Feed de MediaMarkt → precio más bajo de hoy de cada producto vigilado (entre colores)."""
    mejor, eans = {}, []
    for item in raw or []:
        titulo = (item.get("name") or "").strip()
        # Solo el principio del título: los accesorios lo dicen ahí ("Funda - …", "Cable …");
        # más adelante, "soporte para Apple Pencil" es una característica del iPad, no un accesorio
        if not titulo or _NO.search(titulo[:45]):
            continue
        for slug, rx in _RX:
            if not rx.search(titulo):
                continue
            if _es_pack(titulo, slug):
                break
            p = _precio(item)
            if p <= 0:
                break
            e = _ean(item)
            if e:
                eans.append((slug, e))
            off = (item.get("offers") or [{}])[0]
            if slug not in mejor or p < mejor[slug][0]:
                mejor[slug] = (p, off.get("productUrl", ""), titulo,
                               ((item.get("productImage") or {}).get("url") or ""))
            break
    try:
        n = _guardar(mejor, "MediaMarkt", eans)
        print(f"   👁️  Vigilados: MediaMarkt {n}/{len(LISTA)} productos con precio hoy")
        return n
    except Exception as e:
        print(f"   ⚠️  vigilados MediaMarkt: {e}")
        return 0


def indice_ean() -> dict:
    """{ean sin ceros a la izquierda: slug}."""
    with sqlite3.connect(DB_PATH) as con:
        _init(con)
        return {e.lstrip("0"): s for s, e in con.execute("SELECT slug, ean FROM vigilados_ean")}


def registrar_tiendas(vig: dict) -> int:
    """vig = {(slug, tienda): (precio, url, titulo, imagen)} → una fila por producto/tienda/día."""
    por_tienda: dict = {}
    for (slug, tienda), v in vig.items():
        if _es_pack(v[2], slug):
            continue
        por_tienda.setdefault(tienda, {})[slug] = v
    total = 0
    for tienda, mejor in por_tienda.items():
        try:
            n = _guardar(mejor, tienda)
            total += n
            print(f"   👁️  Vigilados: {tienda} {n} productos con precio hoy")
        except Exception as e:
            print(f"   ⚠️  vigilados {tienda}: {e}")
    return total


def registrar_por_ean(raw: list, tienda: str) -> int:
    """Feeds sin los mismos títulos (PCBox…): se cruza por EAN aprendido de MediaMarkt."""
    try:
        with sqlite3.connect(DB_PATH) as con:
            _init(con)
            idx = {e.lstrip("0"): s for s, e in con.execute("SELECT slug, ean FROM vigilados_ean")}
    except Exception as e:
        print(f"   ⚠️  vigilados {tienda}: {e}")
        return 0
    if not idx:
        return 0
    mejor = {}
    for item in raw or []:
        slug = idx.get(_ean(item))
        if not slug or _es_pack(item.get("name") or "", slug):
            continue
        p = _precio(item)
        if p <= 0:
            continue
        off = (item.get("offers") or [{}])[0]
        if slug not in mejor or p < mejor[slug][0]:
            mejor[slug] = (p, off.get("productUrl", ""), (item.get("name") or "").strip(),
                           ((item.get("productImage") or {}).get("url") or ""))
    try:
        n = _guardar(mejor, tienda)
        if n:
            print(f"   👁️  Vigilados: {tienda} {n} productos con precio hoy")
        return n
    except Exception as e:
        print(f"   ⚠️  vigilados {tienda}: {e}")
        return 0


# ══════════════════════════════════════════════════════════════════════════════
# AMAZON — por ASIN. Amazon no tiene feed: se lee la tarjeta de búsqueda, como el
# resto del pipeline (las fichas /dp/ dan CAPTCHA desde Hetzner; la búsqueda no).
#   1) Una vez por producto: se busca su EAN en Amazon y se guarda el ASIN, solo si el
#      título coincide (marca + modelo) y el precio es razonable frente a MediaMarkt.
#   2) Cada día: búsqueda por ASIN → precio. Pocos por ciclo (Amazon frena a partir de
#      ~30 búsquedas seguidas) y cada producto una sola vez al día.
# ══════════════════════════════════════════════════════════════════════════════
import urllib.parse as _up

_NO_NUEVO = re.compile(r"reacondicionad|renewed|refurbished|seminuevo|segunda mano|usado|"
                       r"\bopen box\b|como nuevo|grado [abc]\b", re.I)
_VARIANTES = {"pro", "max", "plus", "ultra", "mini", "air", "lite", "fe", "slim", "classic", "+"}
_GENERICAS = {"gen", "wi", "fi", "gb", "con", "de", "la", "el", "y", "bt", "mm", "pack", "ª"}


def _palabras(nombre: str) -> list:
    n = re.sub(r"\([^)]*\)", " ", nombre.lower())          # fuera capacidades entre paréntesis
    return [w for w in re.findall(r"[a-z0-9áéíóúñ+]+", n) if len(w) >= 2 and w not in _GENERICAS]


_UNIDAD = re.compile(r"^\d+(?:gb|tb|mb|mah|mm|cm|hz|w|v|ml|kg|bar|pa|ghz|mhz|mp|fps|rpm|ppp|dpi|lm|nits|l)$")


def _codigos(texto: str) -> set:
    """Códigos de modelo («9675cc», «ec685», «bn750eu», «exam440»): letras y ≥3 cifras."""
    t = re.sub(r"\\.", " ", (texto or "").lower())
    return {w for w in re.findall(r"[a-z0-9]+", t)
            if len(w) >= 4 and re.search(r"[a-z]", w) and len(re.findall(r"\d", w)) >= 3 and not _UNIDAD.match(w)}


def _numeros_modelo(nombre: str) -> list:
    """[(palabra anterior, número)] que forman parte del modelo («Switch 2», «iPhone 17»,
    «S26», «Watch8»). Sin las cifras de especificación («144 Hz», «1200 W»)."""
    n = re.sub(r"\([^)]*\)", " ", nombre.lower())
    n = re.sub(r"\b\d+\s*(?:hz|w|mah|bar|pa|l|ml|gb|tb)\b", " ", n)
    palabras = re.findall(r"[a-z0-9]+", n)
    return [(palabras[i - 1] if i else "", w) for i, w in enumerate(palabras)
            if re.search(r"\d", w) and w not in ("5g", "4g") and not _codigos(w)]


def _mismo_codigo(a: str, b: str) -> bool:
    """9675cc ≠ 9517s (otro modelo); hx9911 ≈ hx9913 y bn750 ≈ bn750eu (color/versión)."""
    if a.startswith(b) or b.startswith(a):
        return True
    comun = len(os.path.commonprefix([a, b]))
    return comun >= min(len(a), len(b)) - 1


def _coincide(nombre: str, titulo_amazon: str, por_ean: bool = False, patron: str = "") -> bool:
    """Buscando por nombre: TODAS las palabras del nombre en el título de Amazon.
    Buscando por EAN el resultado ya es ese producto: basta con 2 palabras (el precio
    se comprueba aparte), porque Amazon escribe "LG OLED65C54LA" y no "OLED C5 65"."""
    t = titulo_amazon.lower()
    # Nunca reacondicionados ni de segunda mano (Amazon los mezcla en la búsqueda)
    if _NO_NUEVO.search(t):
        return False
    # Capacidad: si el nombre la fija ("256 GB"), el título debe llevar ESA y ninguna otra
    cap = {c.replace(" ", "") for c in re.findall(r"\b(\d+\s?(?:gb|tb))\b", nombre.lower())}
    if cap:
        en_t = {c.replace(" ", "") for c in re.findall(r"\b(\d+\s?(?:gb|tb))\b", t)}
        # 8 GB / 12 GB de RAM no cuentan como almacenamiento… salvo que lo vigilado sea
        # justo de esa capacidad (Kindle de 16 GB)
        if all(int(c[:-2]) > 16 for c in cap if c.endswith("gb")):
            en_t = {c for c in en_t if not (c.endswith("gb") and int(c[:-2]) <= 16)}
        if not cap & en_t or en_t - cap:
            return False
    pal = _palabras(nombre)
    # "iPhone 17" no es "iPhone 17 Pro": una variante en el modelo (principio del título)
    # que nuestro nombre no tiene descarta el resultado
    extra = set(re.findall(r"[a-z0-9+]+", t[:60])) & _VARIANTES
    if extra - set(_palabras(nombre)):
        return False
    if re.search(r"[a-z0-9]\+(?!\s?\d)", t[:60]) and "+" not in nombre:       # "Note 15 Pro+", "S26+" (no «4+128GB»)
        return False
    # ── Que sea EL MISMO producto (9-dic-2026: la «Switch 2» de Amazon era la Switch 1, y
    # los dos Galaxy Watch8 de 44 mm eran el de 40 mm Bluetooth) ──
    if _PACK.search(titulo_amazon) and not _PACK.search(nombre):
        return False
    t_junto = re.sub(r"\s+", "", t)
    for antes, w in _numeros_modelo(nombre):
        # Las cifras solas, sueltas («Switch 2») o pegadas a su palabra («Ultra2»); con letras
        # pueden ir dentro de un código («OLED55C64LA» → c6)
        suelto = re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t)
        if not suelto and (antes + w) not in t_junto and not ((re.search(r"[a-z]", w) or len(w) >= 3) and w in t_junto):
            return False
    nl = nombre.lower()
    mm_n = set(re.findall(r"(\d+)\s?mm", nl))
    mm_t = set(re.findall(r"(\d+)\s?mm", t))
    if mm_n and mm_t and not mm_n & mm_t:
        return False
    movil = r"\blte\b|\b4g\b|cellular|e-?sim"
    if re.search(r"\blte\b|\b4g\b", nl) and not re.search(movil, t):
        return False
    if re.search(r"\bbt\b", nl) and re.search(movil, t):
        return False
    # Código de modelo: si los dos lo dicen, tiene que ser el mismo (Braun 9675CC ≠ 9517s)
    cp, ct = _codigos(patron), _codigos(t)
    if cp and ct and not any(_mismo_codigo(a, b) for a in cp for b in ct):
        return False
    hay = [w for w in pal if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t)]
    return bool(pal) and (len(hay) >= min(2, len(pal)) if por_ean else len(hay) == len(pal))


def _referencias(con) -> dict:
    """{slug: mediana de lo que cuesta en las demás tiendas (7 días)}. La mediana y no el
    mínimo: un marketplace barato abría la puerta a otro modelo en Amazon."""
    precios: dict = {}
    for s, p in con.execute("SELECT slug, precio FROM vigilados_precios WHERE tienda != 'Amazon' "
                            "AND tienda NOT LIKE '%·%' AND fecha >= date('now','-7 days')"):
        precios.setdefault(s, []).append(p)
    return {s: sorted(v)[len(v) // 2] for s, v in precios.items() if v}


def _init_asin(con):
    con.execute("""CREATE TABLE IF NOT EXISTS vigilados_asin (
        slug TEXT PRIMARY KEY, asin TEXT, titulo TEXT, buscado_en TEXT)""")


async def _tarjetas(page, url):
    await page.goto(url, timeout=25000, wait_until="domcontentloaded")
    return await page.locator('[data-component-type="s-search-result"][data-asin]').all()


async def _titulo_tarjeta(card) -> str:
    for sel in ("h2 span", "h2 a span", ".a-text-normal"):
        loc = card.locator(sel)
        if await loc.count() > 0:
            t = (await loc.first.inner_text()).strip()
            if t:
                return t
    return ""


async def vigilar_amazon(context, extraer_precios, max_por_ciclo: int = 10) -> int:
    """Precio de Amazon de los productos vigilados. `extraer_precios` es
    flipazo_main._extraer_precios_busqueda (ya descarta el precio por unidad)."""
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with sqlite3.connect(DB_PATH) as con:
        _init(con); _init_asin(con)
        asins = {s: a for s, a in con.execute("SELECT slug, asin FROM vigilados_asin")}
        hechos = {s for (s,) in con.execute(
            "SELECT slug FROM vigilados_precios WHERE tienda='Amazon' AND fecha=?", (hoy,))}
        ref_mm = _referencias(con)
        eans = {}
        for s, e in con.execute("SELECT slug, ean FROM vigilados_ean"):
            eans.setdefault(s, e)
        # Búsqueda de ASIN fallida: no reintentar hasta pasados 7 días
        buscados = {s for (s,) in con.execute(
            "SELECT slug FROM vigilados_asin WHERE asin IS NULL AND buscado_en >= date('now','-7 days')")}

    nombres = {s: n for s, n, _c, _r in LISTA}
    pendientes = [s for s, *_ in LISTA if s not in hechos and not (s not in asins and s in buscados)]
    pendientes = [s for s in pendientes if asins.get(s)] + [s for s in pendientes if s not in asins]
    if not pendientes:
        return 0

    page = await context.new_page()
    precios, nuevos_asin, n = {}, [], 0
    try:
        for slug in pendientes[:max_por_ciclo]:
            n += 1
            asin = asins.get(slug)
            try:
                if not asin:
                    # 1) Descubrir el ASIN: por EAN y, si no sale, por nombre
                    asin_ok, tit_ok = None, ""
                    consultas = ([eans[slug]] if slug in eans else []) + [re.sub(r"\([^)]*\)", "", nombres[slug]).strip()]
                    for q in consultas:
                        por_ean = q.isdigit()
                        for card in (await _tarjetas(page, "https://www.amazon.es/s?k=" + _up.quote(q)))[:3 if por_ean else 6]:
                            a = await card.get_attribute("data-asin") or ""
                            tit = await _titulo_tarjeta(card)
                            if len(a) != 10 or not _coincide(nombres[slug], tit, por_ean, _PATRONES.get(slug, "")):
                                continue
                            p, _ = await extraer_precios(card)
                            ref = ref_mm.get(slug)
                            if p <= 0 or (ref and not (0.7 * ref <= p <= 1.35 * ref)):
                                continue        # otro modelo, otra capacidad o un accesorio
                            asin_ok, tit_ok = a, tit
                            precios[slug] = (p, f"https://www.amazon.es/dp/{a}?tag=flipazo-21", tit[:200], "")
                            break
                        if asin_ok:
                            break
                    nuevos_asin.append((slug, asin_ok, tit_ok[:200], hoy))
                    continue
                # 2) Precio del día por ASIN
                for card in await _tarjetas(page, "https://www.amazon.es/s?k=" + asin):
                    if (await card.get_attribute("data-asin")) != asin:
                        continue
                    p, _ = await extraer_precios(card)
                    if p > 0:
                        img = ""
                        im = card.locator("img.s-image")
                        if await im.count() > 0:
                            src = await im.first.get_attribute("src") or ""
                            img = "" if src.startswith("data:") else src
                        precios[slug] = (p, f"https://www.amazon.es/dp/{asin}?tag=flipazo-21",
                                         (await _titulo_tarjeta(card))[:200], img)
                    break
            except Exception as e:
                print(f"   ⚠️  vigilados Amazon {slug}: {str(e)[:80]}")
    finally:
        await page.close()

    if nuevos_asin:
        with sqlite3.connect(DB_PATH) as con:
            _init_asin(con)
            con.executemany("INSERT OR REPLACE INTO vigilados_asin (slug, asin, titulo, buscado_en) "
                            "VALUES (?, ?, ?, ?)", nuevos_asin)
    guardados = _guardar(precios, "Amazon")
    encontrados = sum(1 for _s, a, _t, _f in nuevos_asin if a)
    print(f"   👁️  Vigilados Amazon: {n} consultas · {guardados} precios · "
          f"{encontrados}/{len(nuevos_asin)} ASIN nuevos")
    return guardados
