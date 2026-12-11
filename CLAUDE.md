# Flipazo — Contexto del Proyecto para Claude Code

Canal de deals automatizado para España. Descuento ≥40% sobre precio histórico, filtrado con IA, publicado en Telegram y web (flipazo.es).

**Modelo de negocio:** freemium (deals públicos) + premium 3,90€/mes (tiempo real, canal privado).  
**Estado:** En producción en Hetzner. Pipeline completo funcionando. Threads activo (@flipazo.es). Pendiente: premium/Stripe, WhatsApp.

---

## Infraestructura de producción

| Componente | Detalle |
|---|---|
| Servidor | Hetzner VPS — IP `204.168.199.253` |
| Directorio app | `/home/flipazo/app/` ← **SIEMPRE subir aquí con scp** |
| Python env | `/home/flipazo/app/venv/bin/python` |
| Base de datos | SQLite en `/home/flipazo/app/flipazo_deals.db` |
| Archivo | `/home/flipazo/app/archivo/` (fuera de git, `flipazo:flipazo` 2775): foto diaria de TODO el feed AWIN y de cada feed TD + catálogo mensual + lo podado de `price_history`. Ver `scrapers/archivo.py`. **Sin copia fuera del servidor todavía** |
| Web frontend | Vercel (auto-deploy desde GitHub push a `main`) |
| Repo GitHub | `https://github.com/giorgicorgi/Flipazo-V1` |
| Auto-deploy | `/home/flipazo/app/auto-deploy.sh` — cron cada 10 min |

**Servicios systemd:** `flipazo.service` (pipeline) · `flipazo-api.service` (uvicorn `api:app`, puerto 8081 — sirve `/api/deals`) · `flipazo-analytics.service` (uvicorn `analytics.tracker:app`, puerto 8080 — `/r/{id}` + `/stats`). nginx (80/443) hace reverse-proxy.

> ⚠️ Al desplegar **`api.py`** hay que reiniciar **`flipazo-api.service`** (NO el analytics). El `_ensure_schema` de api.py (migraciones de columnas + arranque del verificador de precios) corre en el `startup` de ESE servicio.

### Comandos de operación

```bash
# Deploy: git push → auto-deploy en ≤10 min
git add flipazo_main.py && git commit -m "fix: ..." && git push origin main

# Deploy inmediato: scp + restart
scp /Users/jorgeu/Desktop/Flipazo/flipazo_main.py root@204.168.199.253:/home/flipazo/app/flipazo_main.py
ssh root@204.168.199.253 "systemctl restart flipazo.service"

# Deploy inmediato de api.py → reiniciar flipazo-api.service (puerto 8081)
scp /Users/jorgeu/Desktop/Flipazo/api.py root@204.168.199.253:/home/flipazo/app/api.py
ssh root@204.168.199.253 "systemctl restart flipazo-api.service"

# Logs
ssh root@204.168.199.253 "journalctl -u flipazo.service -f --no-pager"
ssh root@204.168.199.253 "tail -30 /home/flipazo/app/deploy.log"

# DB (sqlite3 CLI no instalado — usar Python)
ssh root@204.168.199.253 "/home/flipazo/app/venv/bin/python -c \"
import sqlite3; con = sqlite3.connect('/home/flipazo/app/flipazo_deals.db')
for r in con.execute('SELECT titulo[:60], publicado_en FROM deals_publicados ORDER BY publicado_en DESC LIMIT 10').fetchall(): print(r)
\""
```

---

## Archivos clave

```
flipazo_main.py          ← MONOLITO PRINCIPAL (~2100 líneas, todo el pipeline)
api.py                   ← FastAPI: /api/deals + /r/{id} redirect
index.html               ← Frontend web (Vercel, scroll infinito, categorías)
affiliate/link_builder.py ← URLs afiliado por tienda (Amazon/Awin/Tradedoubler)
analytics/tracker.py     ← FastAPI analytics puerto 8080: /r/{id} + /stats
scrapers/tradedoubler_feed.py ← Feeds Tradedoubler (MediaMarkt/PCBox/ToniPons)
scrapers/pss_email.py    ← Lector Gmail IMAP para eventos PSS
discovery/               ← scoring.py + emotional_layer.py (hooks con Haiku)
.env                     ← Variables de entorno (NO subir a Git)
```

---

## Pipeline — Constantes clave en flipazo_main.py (~líneas 36-180)

- `DESCUENTO_MINIMO = 40` — % mínimo para cualquier deal. **Innegociable: nunca se baja de 40.**
  Única excepción: gran electrodoméstico (≥300€, `_GRAN_ELECTRO_RE`) desde el 30%, y solo porque
  la card lleva la nota *"No llega al −40%, pero en un electrodoméstico así es un buen ahorro"*.
  Subirlo por encima de 40 sí vale (Esdemarca/Desigual/Toni Pons al 50%). Para limitar el VOLUMEN
  de una tienda se usa un tope por ciclo (`_TD_CAP_POR_TIENDA`, `_AWIN_CAP`), **nunca el umbral**:
  confundirlos tuvo a Toni Pons 100 días apagada (le pusieron 60% para que no inundara el canal)
- `PRECIO_MINIMO = 25.0` / `PRECIO_MAXIMO = 800.0` (bici: 3500)
- `BENEFICIO_NETO_MINIMO = 20.0` — € mínimo para reventa
- `DEDUP_TTL_HORAS = 96` — TTL deduplicación (4 días)
- `CICLO_FLASH_MIN = 60` / `CICLO_COMPLETO_MIN = 120`
- `_SCORE_AUTO_APROBAR = 70` / `_SCORE_AUTO_DESCARTAR = 22`
- `RATIO_PRECIO_REF_INFLADO = 1.25` — detección precios inflados vs CCC

**Filtrado:** `PALABRAS_PROHIBIDAS` con frases específicas (NO subcadenas genéricas: `"café en grano"` ✓, `"café"` ✗). `_TALLA_RE` filtra ropa con tallas de letra (S/M/L/XL) pero permite tallas numéricas (zapatos).

**Scoring:** Pre-scorer local (sin IA) → zona gris (22-69 pts) → Claude Haiku. Discovery layer: `asignar_tags()` + `generar_hooks_batch()` (Haiku) enriquecen deals nuevos con tags emocionales y hook/social_context.

**¿Sigue siendo oferta? La tienda manda (9-dic-2026, decisión del usuario):** si la tienda que lo vende dice que es una oferta (su «antes»/PVP es mayor y la rebaja llega al −40 %), ES una oferta, diga lo que diga nuestro historial. Nuestro historial solo sirve para lo positivo (la etiqueta de precio mínimo) y para juzgar las ofertas cuyo «antes» calculamos nosotros. Dos jueces, uno por oferta (`scrapers/veredicto.py`, revisión diaria de api.py): «antes» de la tienda → `revisar_rebaja_de_tienda` mira la foto de hoy de su feed (`TIENDA_MANDA`; al añadir una tienda con precio anterior fiable, añadirla ahí); «antes» nuestro (Decathlon, ToysRus, `_SOLO_HISTORICO`, `_FEEDS_HISTORIAL`, `hist_pid`) → regla de los 30 días.

**Deduplicación:** SQLite, PRIMARY KEY `deal_id` = MD5(`tienda:asin_o_titulo`), TTL 96h.

**CCC:** `_scrape_ccc(asin)` → `(precio_min, precio_promedio)`. Si `precio_original > promedio × 1.25` → referencia inflada → recalcular o descartar.

---

## Tiendas

| Tienda | Fuente | Estado |
|---|---|---|
| Amazon | 315 búsquedas departamento × marca (`_AMAZON_MARCAS`, 45/ciclo en rotación → barrido cada ~7 h) + /deals. El nodo de descuento de la URL ya **no** garantiza ≥40%: lo filtra `_precio_aceptable` | ✅ |
| MediaMarkt | Playwright + Feed TD (fid=24915, ~544 deals/día) | ✅ |
| PCBox | Feed TD (fid=50247) → **modo historial** (`_FEEDS_HISTORIAL`) desde 30-nov-2026 | ⚠️ Su `PreviousPrice` = precio actual en el 99% (26.406/26.649): publicaba ~3 deals/mes. Ahora se registra el catálogo entero (~23k obs/día) y publica bajadas reales propias + cruce Amazon. **Mudo hasta ~7-dic** (`MIN_DIAS=7`) |
| Toni Pons | Feed TD (fid=118025, ~248 deals/día, calzado) | ✅ |
| PcComponentes | 5 URLs Playwright (networkidle, slugs ≥2 guiones) | ⏸️ **Pausado** (`_SCRAPERS_PAUSADOS`, 1-dic-2026): Cloudflare bloquea la IP del servidor desde jul-2026 |
| Decathlon | Feed propio de afiliado (id=107, `scrapers/decathlon_feed.py`) + histórico `decathlon_precios` | ✅ (26-nov→1-dic el feed llegó vacío; ahora un XML sin productos se reintenta en ~2 h) |
| Worten | 5 secciones Playwright | ❌ Sin implementar (no existe scrape_worten) |
| El Corte Inglés | 10 secciones Playwright | ⚠️ Cloudflare, circuit breaker 60min |
| ~~Mammoth Bikes~~ | 10 outlet pages | ❌ **Retirada 1-dic-2026** (código fuera; está en git). Antes: ⏸️ Pausado (1-dic-2026): Cloudflare bloquea la IP del servidor desde el 9-oct-2026 (403 en toda la web, robots.txt incluido; desde red doméstica carga). Sin programa de afiliados: nunca dio comisión |
| ~~Barrabes~~ | 2 URLs Playwright | ❌ **Retirada 1-dic-2026** (código fuera; está en git). Antes: ⏸️ Pausado (1-dic-2026): mismo bloqueo y misma fecha que Mammoth. Daba ~119 ofertas/ciclo pero sin comisión (no está en AWIN ni TD). Vuelta: feed de su programa de afiliados o proxy residencial |
| Private Sport Shop | Gmail IMAP + Playwright | ⚠️ Cloudflare, circuit breaker |
| Beep | Feed TD (fid=51903) | ❌ PreviousPrice = MSRP → falsos descuentos |
| ToysRus | Feed TD (fid=21529, **productsUnlimited** desde 1-dic-2026) + histórico propio (`scrapers/toysrus_feed.py`, tablas `toysrus_precios`/`toysrus_productos`, clave EAN) | ⚠️ Hasta el 1-dic-2026 paginaba `products.json` y TD daba 400 en la página 11: registraba ~480 productos/día de 32.891 (3.886 EAN en 6 meses) y nunca publicó. Ahora ~16.700/día; los EAN nuevos necesitan 7 días de historial (~8-dic). 12.811 filas son Prénatal (ropa de bebé). NO añadir a `_FEEDS_HISTORIAL` (duplicado) |
| ~~OneBioShop~~ | Feed TD (fid=117666) | ❌ **Retirada 1-dic-2026**: TD responde "Feed is not active" |
| Lidl | Feed TD (fid=37926), `_FEEDS` publicable | ✅ 1-dic-2026. 22.736 productos; `previousPrice` (minúscula: `_get_field` ya no distingue mayúsculas) solo en el 12%, mediana −17% → ~14 deals ≥25 € y ≥40%. Marcas propias (Parkside, Silvercrest, Livarno, Esmara) |
| Merkal | Feed TD (fid=39842), `_FEEDS_HISTORIAL` | ⚠️ 1-dic-2026, modo histórico: sin ningún precio anterior ni EAN, una fila por talla ("- Talla: 33"). ~10.900 obs/día; publica bajadas propias desde ~8-dic, una por modelo (las tallas se agrupan al publicar) |
| Tiendanimal | Feed TD (fid=50625, `sale_price`) → Mascotas | ✅ Directo. **No publicó nada hasta el 30-nov-2026** por un bug, no por falta de ofertas: el feed manda `availability="in_stock"` (guion bajo) y los filtros TD solo aceptaban `"in stock"` → 16.643 productos descartados. Tras el arreglo: ~15 deals ≥25 € y ≥40% (Leeby, Hill's) |
| ~~Privé by Zalando~~ | Feed AWIN | ❌ **Retirada 12-ago-2026**: dieron de baja su programa de AWIN. Dejó de aparecer en el feed el 28-jun y nunca publicó un solo deal. Quedan 188.022 filas huérfanas en `price_history` |
| ~~PcComponentes~~ (afiliación) | Programa propio de recomendadores (UTM), **no AWIN** | ❌ **No hay afiliación** (lo confirma el usuario el 9-dic-2026: PcComponentes nunca nos aceptó, ni su programa ni AWIN). Los enlaces llevan `utm_source` pero no pagan comisión. No decir en ninguna página que trabajamos con ellos. Scraping además pausado por Cloudflare |
| Carrefour | Feed AWIN (fid 76395,98228 = "Carrefour Supermercado Online") | ⚠️ Marketplace B2B ruidoso → **modo histórico** (`_SOLO_HISTORICO`) + allowlist de consumo (`_CARREFOUR_KEEP`) − blocklist (`_CARREFOUR_SKIP`) en `awin_feed.py`. Publica bajadas reales propias (~2 sem) |
| Foot Locker | Feed AWIN 2 (fid 78257, `AWIN_FEED_URL_2`) | ✅ **Publicable directo**: `product_price_old` real en 8.185/49.742 filas. 48k productos ≥25€, ~628 con ≥40%. Nike/Adidas/Jordan/New Balance/Puma → `calzado`. Repite modelo por talla: `_clave_familia` las agrupa |
| TodoConsolas | Feed AWIN 2 (fid 101515, `AWIN_FEED_URL_2`) | ⚠️ **El 79% es segunda mano** (`condition`: 19.754 used, 89 refurbished, 5.028 new): desde el 1-dic-2026 `awin_feed` les añade "· Segunda mano"/"· Reacondicionado" al título → categoría `reacondicionados` (exclusiva, oculta en la web hasta que haya alguna viva) y, en precios vigilados, tienda aparte que no cuenta como mejor precio. **Modo histórico**: `product_price_old` vacío en las 24.596 filas; `rrp_price` es PVP inflado (mediana −15%, trampa Beep). 6.225 productos ≥25€. Videojuegos/consolas/merch → `tecnologia` |

**TD feeds:** Caché 23h en memoria. `offer["priceHistory"][0]["price"]["value"]` = precio actual. `TD_PUBLISHER_ID` debe ser el SITE ID (3481714), NO el publisher ID (2468812).

**TD vouchers (cupones):** `TRADEDOUBLER_VOUCHER_TOKEN` es el token de tipo **VOUCHERS/SITE** (rango Flipazo 3481714) — el de productos da 403 y el de PUBLISHER es otro distinto. El panel de TD (Gestión de anuncios → Vouchers) es la fuente de verdad para contrastar: la columna Status dice EN VIVO / NO INICIADO y las fechas son las mismas que devuelve la API.

---

## API y Frontend

**api.py endpoints:**
- `GET /api/deals?limit=50&offset=0&tipo=OFERTA&tienda=Amazon&estado=vivas|expiradas`
- `GET /api/deals/count` (`total` = histórico, `vivas` = activas)
- `GET /r/{deal_id}?canal=web` → redirect afiliado + tracking
- `GET /r/c/{promo_id}` (cupón) · `GET /r/p/{slug}?t=<tienda>` (precio vigilado) · `GET /r/x/{host}` (beacon de otras webs) · `POST /api/v` (página vista)
- `GET /admin/metricas?dias=30` → panel **Métricas** de /elmeromero (`analytics/metricas.py`)

**Métricas (7-dic-2026):** todo clic hacia fuera pasa por `/r/…` o por el beacon de `fz-metricas.js` (incluido en todas las páginas: `<script src="/fz-metricas.js" defer>`) con `tipo`, `lugar` (`data-lugar` del contenedor o su id), `origen` de la visita y `sesion`. Persona/bot/prueba se decide al LEER (`Clasificador`): admin con sesión abierta o IP de `ips_test` (se anota sola al abrir el panel) = prueba. Cada enlace de afiliado lleva etiqueta (`link_builder.etiquetar` = `FZ.etiquetar`): AWIN `clickref/2/3`, TD `epi/epi2`; Amazon solo por tag de canal (`AMAZON_TAGS_CANAL`, tags creados en su panel). Ventas: AWIN por API cada 3 h (`conversiones`); TD necesita token de informes; Amazon no tiene API. **Al añadir una página nueva: incluir `fz-metricas.js`; un bloque nuevo con enlaces: darle `data-lugar`.**

**Logos de tienda (prueba desde el 9-dic-2026):** la pastilla de la esquina de cada tarjeta lleva el logo en lugar del nombre, **con los colores de cada marca** (piden no cambiarlos; la uniformidad la dan la pastilla blanca y el mismo peso visual). PNG en `logos/` generados por `scripts/logos_tiendas.py` desde la carpeta «Logos Tiendas», y el mapa `_LOGOS_TIENDA` en index.html. **Para volver al texto: `_LOGOS_TIENDA_ON = false`.** Tienda sin logo = texto como antes.

**Oferta del día (10-dic-2026):** una por navegador y día (localStorage `flipazo_deal_dia`), pero sorteada (ponderada) entre las 8 primeras de `/api/deals/del-dia`, que ordena por ATRACTIVO las vivas y confirmadas en 48 h, de ≥25 €, con foto y sin Esdemarca/Desigual: (nota del pipeline + 0,4×descuento + ahorro en € con tope de 150) × peso de su categoría según los clics de personas de 30 días (`_dia_pesos_categoria`). Fuera los nichos (`_DIA_NICHO`: caza, pesca, equitación, ropa de bebé, recambios, cables, fundas…), máx. 4 por tienda y una talla/color por modelo. La web exige además marca reconocida (`_detectarMarca`) y título sin entidades HTML. Antes era «la de mayor descuento de lo cargado» y salía un maletín para armas largas. La tarjeta lleva la misma barra Me gusta · Expiró · Comentarios que las del listado (`_votosHtml`).

**Explorar (10-dic-2026):** una fila por CATEGORÍA ordenada por nº de ofertas vivas (`_mhCatFila`), Juguetes arriba, Deportes en un solo carrusel (intercala subdeportes), Electrónica con sus 3 subcategorías de ≥25 ofertas (`_mhTecSubfilas`) y «Explorar productos por tienda» con logos (`_renderStoreRow`). Explorar solo pide ofertas vivas.

**Legal:** titular de flipazo.es = Jorge Uribe (aviso legal y privacidad). Sin IDs de afiliado en las páginas; la frase obligatoria de Amazon («En calidad de Afiliado de Amazon…») va en el aviso legal y en el pie. Logo SIN ™: se probó el 10-dic-2026 y al usuario no le gustó. **Privacidad (10-dic-2026):** `/privacidad` y `/cookies` son CORTAS a propósito (el usuario no quiere páginas hiperdetalladas): lo mínimo del art. 13 RGPD en 5 puntos, y el titular en texto corrido, no en tabla. Al añadir una tabla con datos personales, un proveedor nuevo o una cookie, actualizar `/privacidad` y `/cookies`. El plazo de 12 meses para IP/navegador de visitas y clics lo aplica `metricas.anonimizar_antiguos` (`MESES_DATOS_TECNICOS`) una vez al día: si cambia uno, cambiar el otro.

**index.html:** `USE_MOCK` activo solo en `file://` o localhost. `PAGE_SIZE = 24`. Categorías asignadas client-side por regex. `pollNew()` cada 5 min. IntersectionObserver en `#js-sentinel`.

**Afiliados (`affiliate/link_builder.py`):**
- Amazon → `?tag=flipazo-21`
- MediaMarkt/PCBox/Beep/ToysRus/Billabong/Cole Haan/Element/Elliotti/Beauty Corner → Tradedoubler deep link (`TD_PUBLISHER_ID=3481714`)
- PcComponentes/ECI/PSS → Awin (MIDs pendientes aprobación)
- Mammoth Bikes → Awin si configurado, sino URL directa

---

## Estado del desarrollo (mayo 2026)

| Módulo | Estado |
|---|---|
| Pipeline principal | ✅ Producción |
| Todos los scrapers activos | ✅ (ver tabla Tiendas) |
| Scoring Claude Haiku | ✅ Pre-scorer + zona gris |
| Discovery (hooks + tags) | ✅ Haiku, solo deals nuevos |
| Detección descuentos falsos CCC | ✅ |
| Análisis Wallapop | ✅ Solo ARBITRAJE |
| Publisher Telegram | ✅ Canal público |
| API FastAPI + Analytics | ✅ |
| Frontend Vercel | ✅ Scroll infinito, categorías, hamburguesa |
| Afiliados Amazon + TD | ✅ |
| Afiliados Awin | ⚠️ Solo MediaMarkt fallback activo |
| Threads (@flipazo.es) | ✅ Auto-publica cada deal; token auto-renovado 24h |
| Boletín "Para ti" por correo | ⚠️ Código y cron listos (`scripts/newsletter_para_ti.py`, `0 8 * * *`). Frecuencia a elección: diario/alternos/semanal/días concretos. **Falta el proveedor SMTP**: sale por el Gmail de la verificación, que no sirve para boletines (≈500/día, sin bajas ni rebotes → spam). Configurar `SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS` (Brevo: `smtp-relay.brevo.com:587`) y no hay que tocar código |
| "En su precio mínimo" (`scrapers/vigilados.py`) | ✅ 102 best sellers vigilados a diario desde 30-nov-2026: MediaMarkt (título), PCBox/Carrefour/TodoConsolas (EAN; columna `ean` en los feeds AWIN), Amazon (ASIN descubierto por EAN, 10/ciclo; descarta reacondicionados, otra capacidad y variantes Pro/Max/+). ECI no: su feed manda el EAN vacío. Páginas `www.flipazo.es/precio/<slug>` (las sirve api.py vía rewrite de Vercel) + `/sitemap-precios.xml`. Fila en Explorar. "En su mínimo" solo con ≥14 días de datos. NO es un chollo: no exige −40% |
| Banner de Navidad (29-nov → Reyes) | ✅ 4-dic-2026: UN solo carril horizontal (`#js-nav`, `_navRender`) con tarjeta grande y las tarjetas de juguetes (rojo), tecnología (azul), moda (oro) y deporte (verde) alternadas, cada una con su etiqueta; **mosaico de tamaños** (`_NAV_TAM`: alto 1×4 con 6 productos, std 1×2, ancho 2×2 con un destacado, banda 2×1, mini 1×1 con un solo producto) en una rejilla de 4 filas de 140 px; bloques que llenan columnas sin huecos y una tarjeta de cierre que completa la última. La rotación rehace cada producto con su plantilla (`data-v`: star/spot). Animaciones solo de transform/opacity, en pausa fuera de pantalla; datos de `/api/deals/navidad?tema=` (las 4 a la vez). **Durante la temporada no sale el banner de bienvenida** (`_temporadaNavidad()` en `_shouldShowIntro`); como no llega a enseñarse no se marca visto, así que vuelve solo el 7-ene-2027 |
| "¿Qué regalar?" (asistente con IA) | ✅ 2-dic-2026. Botón 🎁 que brilla abajo a la izquierda (`index.html`, bloque `rg-*`) → cuestionario ADAPTATIVO (catálogos `O` de ocasiones y `R` de destinatarios en el bloque `rg-*`): la ocasión decide para quién puede ser, el destinatario decide si se pregunta género/edad y qué gustos se ofrecen, y las preguntas hablan de tú y nombran a la persona. Al añadir una ocasión o destinatario, pensar qué ya se sabe y qué no tiene sentido preguntar → `POST /api/regalo`: preselección SIN IA de hasta 120 ofertas vivas (presupuesto, gustos, edad: nada de afeitadoras para niños ni juguetes de bebé para adultos; tope 18/tienda) y Claude Haiku 5.5 elige 6-8 con una frase de por qué (solo ids de la lista; `thinking` desactivado: con él el JSON llegaba vacío). Caché 2 h, tope `REGALO_IA_CAP_DIARIO`/`_CAP_IP`; sin IA devuelve la preselección. Clics con `/r/{id}?canal=regalo`; consultas en `regalo_consultas`. **Variedad**: tope por tipo de producto (`_regalo_tipo`: 8 entre los candidatos, 2 en lo que se enseña) y `_REGALO_NO_REGALO` (frigoríficos, grifos, colchones, recambios…). Sin pregunta de texto libre: el estilo es la última y lanza la búsqueda. **Mapa de coherencia (3-dic-2026)**: cada ruta acaba en un segmento (bebé, 3-5, 6-9, 10-13, 14-17, adulto, mayor, para dos, casa) que es un filtro DURO en `_rg_apto` (api.py) — gustos y estilo solo ordenan. Videojuegos de adultos (PEGI 16/18, lista `_RG_VJ_ADULTO`) fuera para menores y a 6-9 años solo franquicias familiares; género también implícito (afeitadora de barba, vestido). La web manda el estilo como clave (`juguete`, `papas`, `jugar`…). **Al tocar el cuestionario o las reglas, pasar `scripts/regalo_mapa.py` en el servidor** (`rgMapa()` enumera las ~2.700 rutas; el script las pasa todas por el buscador sin IA con alarmas propias; ~12 min). El 3-dic: 0 incoherencias. Para 3-5 años hay ~2 candidatos: falta catálogo, no reglas. **8 destinatarios** (pareja, madre o padre, otro familiar, niño o niña, bebé, amigo o amiga, alguien del trabajo, para mí) y sin pregunta de para quién donde el parentesco no cambia el regalo (boda, casa, nacimiento, bautizo, comunión, graduación, jubilación, amigo invisible): el usuario pidió menos fricción. **Solo recomienda lo publicado o confirmado vivo en 48 h** (`vivo_confirmado_en`) Coste medido: ~11.600 tokens de entrada + ~400 de salida por búsqueda ≈ 0,0014 $ con Haiku 5.5 (10× con el respaldo Haiku 4.5). **Gustos mandan (11-dic-2026)**: con «pareja, mujer, deporte + café + zapatillas» proponía un volante Logitech G29 y un altavoz: 41 de 54 candidatas no encajaban con ningún gusto. Ahora, con gustos, solo entra lo que encaja (`_rg_coinciden`; «deporte» incluye running/pádel/montaña/bici/fitness y no los deportes electrónicos) y, si hay menos de 8, hasta 12 regalos clásicos (`_RG_CLASICO`: perfume, reloj, auriculares, bolso…); cupo por gusto entre las 120; lo que encaja vale hasta un 40 % por debajo del presupuesto (`_bajo`); fuera piezas de PC/routers (`_RG_NO_PERSONAL`), nichos (`_RG_NICHO`: caza, pesca, equitación), lo gaming sin gusto que lo pida y las tareas de casa para la pareja (salvo hogar/cocina/café). La IA recibe `encaja_con` por oferta y, tras ella, `_regalo_cubre_gustos` quita las que no encajan (si quedan ≥4) y añade la mejor de un gusto sin cubrir |
| Canal premium Telegram | 🔲 Pendiente |
| Bot Telegram + Stripe | 🔲 Pendiente |
| WhatsApp | ⚠️ Código listo, faltan credenciales WA_TOKEN |

---

## Scheduled trigger y skills

- **Trigger semanal:** `trig_01Um43n8top2mkvYsiFqzVpM` — análisis estático de `flipazo_main.py`. Gestión: https://claude.ai/code/scheduled/trig_01Um43n8top2mkvYsiFqzVpM
- **Skill `scraper-monitor`:** `.claude/skills/scraper-monitor/` — diagnóstico y reparación del pipeline. Invocar con `/scraper-monitor`
- **Skill `ui-ux-pro-max`:** `.claude/skills/ui-ux-pro-max/` — sistemas de diseño UI/UX
- **Agente `tiktok-guionista`:** `.claude/agents/tiktok-guionista.md` — guiones de TikTok/Reels listos para grabar, con estructura Hook · Clímax · Desenlace. Dos formatos: *vibe coding* (pantalla de flipazo.es + recorte del creador contando cómo se construyó con Claude) y *la oferta que me he encontrado*. Saca precios y cifras de la BD de producción: **nada inventado**. No publica, entrega el guion
- **Agente `threads-storyteller`:** `.claude/agents/threads-storyteller.md` — redacta y publica HILOS narrativos (tuiteratura) en Threads @flipazo.es. Universo "el precio real de las cosas". Borrador → aprobación → publica encadenado. Las historias son a mano; los deals los publica el pipeline (`_threads_elegible`, score ≥70)

---

## Blog

Los artículos se escriben en `scripts/blog/posts/<slug>.md` y se generan con `python3 scripts/blog/build.py` (HTML en `blog/`, JSON-LD con FAQPage y `posts.json`). **No editar `blog/*.html` a mano.** Toda cifra sobre Flipazo sale de la BD y se dice de dónde; datos de terceros solo con fuente. Retirados → `scripts/blog/retirados.json` + redirect 308 en `vercel.json`. Tras publicar: `lastmod` en `sitemap.xml` y aviso a IndexNow.

---

## Procedimiento para añadir una tienda nueva

**Obligatorio hacerlo entero.** Saltarse el paso 1 es lo que dejó a El Corte Inglés
2 semanas sin publicar (ver tabla de errores).

1. **Analizar el feed ANTES de integrarlo** — descargarlo y medir, sin suponer:
   - Qué comercios trae, cuántas filas cada uno y **en qué orden** (los feeds AWIN
     concatenan comercios: uno grande empuja a los de detrás).
   - `product_price_old`: ¿es mayor que `search_price` en una parte significativa?
     ¿o viene vacío / igual al precio? ¿`rrp_price` es PVP inflado (trampa Beep)?
   - Cuántos productos superan los umbrales reales (≥25€, ≥40%): ese es el rendimiento.
   - Marcas y categorías dominantes (¿es catálogo de consumo o material profesional?).
2. **Decidir el modo según el paso 1:**
   - `product_price_old` fiable → `_PUBLICABLE`: se publica directo con el filtro de descuento.
   - Sin precio de referencia usable → `_SOLO_HISTORICO`: se registra el precio diario en
     `price_history` y se publican solo las bajadas que detectemos nosotros (`price_drop.py`).
3. **Feed nuevo = URL nueva** (`AWIN_FEED_URL_2..5` en `.env`), no ampliar la existente:
   fallos aislados y ningún comercio desplaza a otro. La apikey **nunca** va a git.
4. **Cablear:** `_MERCHANT_MAP` + `_PUBLICABLE`/`_SOLO_HISTORICO` en `awin_feed.py`;
   `_TIENDAS_FEED_CONFIABLE` en `flipazo_main.py` si el descuento lo verificamos nosotros.
5. **Web:** el panel de Filtros saca las tiendas de `/api/deals/tiendas` (todas las que tienen
   ofertas), así que aparece sola. Añadirla igualmente a `_KNOWN_STORES` en `index.html`
   (respaldo si la API falla, y lo usa el editor de "Para ti") y a `_STORE_LABELS` si el
   nombre del feed no es presentable. Opcional: `_MH_STORES` para el carrusel de Explorar.
6. **Verificar de verdad:** ejecutar el feed, comprobar categoría asignada
   (`_inferir_categoria`), que el enlace de afiliado sea el `aw_deep_link`, que
   `_clave_familia` agrupe variantes (tallas/colores) para no inundar el canal, y que la
   tienda salga en el filtro de la web.

---

## Próximos pasos

1. **Canal premium + Stripe** — `/premium` bot → Stripe Checkout → webhook añade usuario al canal privado
2. **Nuevas fuentes TD** — HP Store (fid=38866), Esdemarca (fid=116972, 107k productos), Quiksilver/Roxy
3. **Resolver ECI y PSS** — feeds Awin cuando se aprueben los MIDs
4. **Más scrapers Playwright** — Sprinter, Zalando Outlet, Garmin Store

---

## Errores conocidos y soluciones

| Error | Causa | Solución |
|---|---|---|
| 0 productos MediaMarkt | Cookie consent / Category IDs caducados | Loop accept cookies + selector dual `/es/product/` + búsquedas por `?sort=discountPercentage_desc` |
| 0 productos PcComponentes | React SPA no hidratada | `wait_for_load_state("networkidle")` + slugs ≥2 guiones |
| Amazon solo una categoría | URLs sin filtro descuento | `rh=p_n_pct-off-with-tax%3A2388626011` en todas las URLs |
| Deal republicado al día siguiente | TTL dedup 24h | Cambiado a 96h |
| Imagen NULL en BD | Amazon lazy loading base64 | Saltar `data:` en src, usar `data-src`/`srcset` |
| Wallapop precio muy alto | Claude estimaba cerca de Amazon | Prompt: marcas premium 60-70%, chinas 40-55% |
| scp al directorio incorrecto | `/root/flipazo-deploy/` | SIEMPRE `/home/flipazo/app/` |
| Cafetera bloqueada | `"café"` como subcadena | Frases específicas: `"café en grano"`, `"café molido"` |
| Descuento falso precio inflado | Amazon sube precio ref. | CCC avg: si `precio_original > avg×1.25` → recalcular o descartar |
| Ropa tallas S/M/L publicada | Sin filtro tallas | `_TALLA_RE` — tallas letra bloqueadas, numéricas permitidas |
| TD feeds 0 deals | Precio en `priceHistory[0]` no en `price.value` | `offer["priceHistory"][0]["price"]["value"]` |
| TD_PUBLISHER_ID incorrecto | Confusión publisher vs site ID | Site ID 3481714 (parámetro `&a=` del deep link) |
| Protector solar de marca no se publica | `"protector"` (genérica) en `PALABRAS_PROHIBIDAS` cazaba "protector **solar**" por subcadena (estaba para protectores de pantalla) | Frases específicas: `"protector de pantalla"`, `"protector de cristal"`, `"protector de cámara"`. Dermocosmética de marca (`_MARCAS_DERMO`) eximida de los bloqueos de cosmética genérica |
| Título de deal no coincide con el producto/URL | Cross-check Amazon emparejaba por SKU coincidente (`_MODELO_RE` tomaba "H-6706" como modelo; un botín y unas fundas de cojín compartían ese código) → título de uno, URL/precio del otro | Cross-check solo para tiendas de electrónica (`_CROSSCHECK_AMAZON_TIENDAS`); `_MODELO_RE` exige ≥2 letras antes del guion; guard `_titulos_comparten_termino` (deben compartir ≥1 palabra real) |
| Descuento falso enorme por precio-por-unidad Amazon | Amazon muestra el precio por unidad (`101,88€ / l`, `52,33€/100 ml`, `X€/kg`) junto al precio; el scraper lo tomaba como `precio_original` → deal ISDIN a -75% (real -15%). El check anti-unidad exigía número tras la barra y no cazaba `/ l` (sin cantidad) | `_extraer_precios_busqueda` + `_extraer_de_deals`: regex de precio-por-unidad con cantidad OPCIONAL + más unidades (l/kg/unidad/metro/pieza/lavado/cápsula) + tolerancia RELATIVA 1% (redondeo). Si `precio_original` = precio/unidad → se descarta → desc 0 → rechazado por <40% |
| Descuento falso por precio-por-unidad con una unidad NUEVA (papel Canon PP-201, 29-nov-2026) | Amazon mostraba "(61,20 €/100 hojas)" junto al precio de 12,24 €; el filtro tenía una LISTA de unidades (ml, l, g, kg, unidad, pieza, lavado, cápsula) y "hojas" no estaba → "antes 61,20 €" (−80%) cuando el real era −28% sobre 16,99 € | `_UNIT_PRICE_RE` en `flipazo_main.py`: cualquier palabra tras "€ /" o "€ por" (con cantidad opcional) es precio por unidad. Nada de listas de unidades: cada unidad que faltaba era un descuento falso |
| Ofertas de junio vivas en noviembre con un precio que ya no existe (Wiz Light Bar "23,90 € · ¡Aún más rebajado!" con 89,99 € reales, 29-nov-2026) | El verificador de `api.py` solo miraba el precio a los 3 y 7 días; después nadie volvía a mirarlo y la etiqueta `mas_rebajado` quedaba puesta para siempre | `_verificar_vigentes()`: cada oferta viva se revisa cada 7 días (500 por pasada, 4 pasadas/día). Por encima del 1er descuento → expirada; si subió o bajó sin pasarse → precio corregido. La web solo enseña "¡Aún más rebajado!" si `precio_verificado_en` tiene <7 días. Primera pasada: 31 expiradas de 500 |
| Filtrar por Moda congelaba el navegador (29-nov-2026) | Con un filtro se descarga el catálogo entero (~80 páginas) y se pintaba TODO: 11.876 tarjetas en el DOM + cabecera/tiendas/hero recalculados en cada página → 53 s de hilo principal bloqueado | Pintado por tandas de 48 (`_gridResto`, se vacía con el scroll), categoría memorizada por oferta (`_catMemo`, WeakMap) y refrescos solo en la 1ª y última página. Medido con Playwright: 0,17 s |
| Descuento enorme en un RECAMBIO (Vela Tribord 5S, Decathlon, 10-ago-2026) | Se aceptó `InitialPrice` del feed como "precio antes" para marcas propias. En los recambios ese campo es el precio del **producto padre**: la vela salió a 399,99€ "antes 2.469,99€" (el velero completo), y sus vecinos —rueda 9,99€, orza 77,99€, mástil 369,99€— heredaban lo mismo. De 11 deals, en 9 nunca habíamos observado ese precio anterior; uno anunciaba 119,99€ "antes 249,99€" llevando 55 días a 49,99€ | `InitialPrice` NO se usa jamás como referencia. Solo vale nuestro histórico (`decathlon_precios`). Contraste obligatorio antes de fiarse de un "precio antes" de feed: ¿lo hemos observado alguna vez? |
| Deal de marketplace con descuento real pero precio malo (Logitech MX Master 2S, Carrefour, 6-ago-2026) | En un marketplace el vendedor fija el precio **y** el "PVP". Estuvo listado a 303-343€ dos semanas y bajó a 179€: `price_drop` detectó un −41% correcto contra su propio histórico… siendo 179€ un 41% **más caro** que en Amazon (127€). El `rrp_price` del feed (258€) también estaba inflado | En `_TIENDAS_MARKETPLACE` la bajada propia NO basta: se exige confirmación de precio en Amazon (`_CROSSCHECK_AMAZON_TIENDAS`) o no se publica. Al convertir a deal de Amazon, NO arrastrar la referencia del marketplace |
| Gmail marcaba `DMARC: FAIL` pese a que DKIM pasaba y alineaba (11-ago-2026) | Había **dos** registros `_dmarc.flipazo.es`: el de GoDaddy (`p=quarantine`) y uno que añadió Brevo (`p=none`). Dos registros = `permerror` → Gmail no autentica nada del dominio. Explicaba también el aviso de Brevo y que el correo cayera en Promociones y no en Spam (con `permerror` no se aplica el `p=quarantine`) | Un solo registro DMARC. **Y comprobarlo desde el servidor, no desde el portátil**: muchas redes interceptan el puerto 53 y responden desde su caché aunque preguntes por IP al autoritativo (se nota por la falta del flag `aa` y el TTL descontado). Ese día una máquina en España veía 2 registros y el servidor 1, preguntando ambas a 97.74.101.32. Vigilante: `scripts/vigilar_dns.py`, cron `15 7 * * *` |
| Ningún correo de verificación de cuenta llegaba nunca | `api.py::_send_email` usaba `SMTP_SSL("smtp.gmail.com", 465)` y **Hetzner bloquea la salida por el 465**. La conexión moría por timeout y el fallo era mudo (solo un `print`) | Puerto **587 + STARTTLS**. Host/puerto/credenciales desde `.env` (`SMTP_HOST/PORT/USER/PASS/MAIL_FROM`). Comprobar con `/dev/tcp` antes de dar por bueno un SMTP: 465 bloqueado, 587 abierto |
| Los cupones de AWIN (los únicos con código) no salían nunca | `awin_promotions.py` aplica un tope de 6 promos por tienda **en orden de llegada**, y AWIN devuelve los cupones AL FINAL de cada anunciante. Con 19 promos de Voghion, las 6 primeras (sin código) llenaban el cupo y sus 4 cupones se descartaban siempre | Ordenar por "tiene código" ANTES de aplicar el tope. **Dato clave de la API**: con `membership: "notJoined"` (camelCase; `notjoined` da 400) se ven las promos de programas no unidos pero **el código viene siempre a `null`** — 0 de 1.000. Para publicar un cupón hay que estar unido al programa |
| "Precio antes" inventado por un pico del feed (Mesa de jardín Saba, Brico Depot, 8-ago-2026) | El precio de referencia era "el más alto sostenido ≥3 días" en la ventana. Bastaba con que un valor erróneo aguantara 3 días para coronarse: la mesa salió a 29,95€ "antes 189€" (−84%) cuando llevaba 14 días a 35€ y los 189€ iban y venían a rachas | La referencia debe ser el precio **dominante**: ≥40% de los días observados (`PRICE_DROP_REF_CUOTA`) además de sostenido. Y se descartan las series en **yoyó** (el precio bajo ya existía antes de que la referencia dejara de estar vigente) |
| Deal con descuento correcto al publicarlo que meses después miente | Un descuento contra el histórico **caduca solo**: si el producto lleva 27 días al precio de oferta, ese ES su precio y la referencia vieja se sale de la ventana. El verificador solo miraba si el precio subía, nunca si la referencia seguía siendo cierta → 38 deals vivos de ECI/Adidas/Deporte Outlet anunciando "−50%" sobre precios de hace un mes | `hist_pid` guarda la clave del producto en `price_history` al publicar, y `revalidar_publicados()` (price_drop.py) caduca cada día lo que ya no se sostiene. Corre solo cuando el feed AWIN se refresca de verdad (`ultimo_fetch_cacheado`), no cada ciclo |
| Cupón publicado antes de poder usarse ("NO INICIADO" en el panel de TD, 12-ago-2026) | Los dos fetchers de cupones descartaban los caducados pero **no miraban `startDate`**. Tres cupones estaban en la web y en Telegram días antes de existir: GARMIN15JULIOMM (empezaba el 14), Resuinsa −20% (el 17), Flash SALES de Desigual (el 21). Un código que aún no vale es peor que no tener cupón | Filtro de inicio en `tradedoubler_vouchers.py` y `awin_promotions.py`, y en el envío a Telegram. **`/api/promociones` filtra por FECHA, no por el `estado` guardado**: así el cupón del día 16 se activa solo, sin depender de que el pipeline lo recapture. La tarjeta muestra la vigencia; ojo: las redes cierran a medianoche y mandan el fin como las **00:00 del día siguiente** → restar 1 s antes de formatear o se anuncia un día de más |
| La misma oferta dos veces en desktop: hero grande + "Deal del momento" (11-ago-2026) | La home de Explorar pintaba el whero dando por hecho que el hero de arriba estaba oculto. Lo está solo al entrar: cualquier `updateHero()` posterior —`pollNew` cada 5 min, `loadMore`, `renderGrid`— lo resucita, y desde ahí se duplica | Un destacado por viewport: en desktop el hero (`updateHero()` al final de `renderMobileHome`), en móvil el whero (allí no hay hero). Los sitios que ocultaban el hero al entrar en Explorar ya no lo hacen |
| Una tienda del feed AWIN deja de dar deals de golpe (le pasó a ECI el 20-jul-2026) | El feed (1,9 M filas) se parseaba **directo del socket** y el bucle hace trabajo por fila → consumidor lento → AWIN cortaba la conexión (`ProtocolError`) a las 150-260k filas. Inofensivo mientras la tienda estuviera al principio, **hasta que entró Carrefour (864k filas) y empujó a ECI a la fila 1.024.428** | Descargar el `.gz` entero a disco y parsear después (`awin_feed.py`, ~98 MB / 60 s). ⚠️ **Al añadir un comercio grande al feed, comprobar el orden**: `MIN/MAX(fecha)` por tienda en `price_history` delata al instante qué tienda dejó de registrarse |
| Clics registrados con IP `127.0.0.1` (23-ago-2026) | nginx en `api.flipazo.es` ponía `X-Real-IP` pero **no** `X-Forwarded-For`, y `api.py` lee `X-Forwarded-For` con `request.client.host` de reserva → la IP guardada era la del propio nginx. Solo se salvaban los clics que entran por el rewrite de Vercel (`flipazo.es/threads`), porque Vercel sí manda `X-Forwarded-For`; los que iban directos a `api.flipazo.es` perdían al visitante | `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` en `/etc/nginx/sites-enabled/api.flipazo.es` (backup en `/root/api.flipazo.es.bak.*`). ⚠️ **Esa config no está en git**: si se reinstala el servidor hay que volver a ponerla. `$proxy_add_x_forwarded_for` respeta la cadena, así que el `.split(",")[0]` de api.py sigue devolviendo al cliente original |
| El contador de conversión de `/mis-links` contaba bots y coincidencias (23-ago-2026) | Dos fallos que se cancelaban a medias y daban un 1% verosímil: (1) **207 de los 265 "visitantes"** eran el crawler de Meta que previsualiza el enlace al renderizar el perfil de Threads — la tabla `clicks` solo guardaba IP y fecha, sin `User-Agent`, así que no había forma de distinguirlos; (2) la conversión no tenía ventana temporal (`d.ts >= b.ts`), valía un clic en un deal semanas después — las dos "conversiones" ocurrieron a 8,5 h y 23,4 h | `analytics/bots.py` (UA + rangos de IP de Meta), columna `clicks.user_agent`, ventana de 30 min, y `/go/{slug}` solo registra los slugs de `_BIO_LINKS`. Real: 88 clics de personas y 57 visitantes, no 366 y 265. **Ojo al leer el panel**: la IP propia cuenta como visitante, y era el 31% de los clics humanos |
| Todo el repo se podía descargar desde flipazo.es (`/api.py`, `/flipazo_main.py`, `/CLAUDE.md` con la IP del servidor) (26-nov-2026) | Vercel publica el repo entero como web estática y no había `.vercelignore` | `.vercelignore` excluye código, scripts y docs. **Al crear una carpeta de código nueva, añadirla allí** y comprobar con `curl -o /dev/null -w '%{http_code}' https://www.flipazo.es/<archivo>` que da 404 |
| `flipazo.es` → `www` responde **307 temporal** en vez de 308 permanente | Es el redirect de dominio de Vercel, que se resuelve en el **edge antes de invocar el despliegue**: la regla equivalente en `vercel.json` (con `has: host`) nunca llega a ejecutarse — comprobado el 18-ago-2026, sigue devolviendo 307 con la regla puesta. Google trata el 307 como temporal y no consolida del todo las señales en la versión www | **Solo se arregla en el panel**: Vercel → Project → Settings → Domains → `flipazo.es` → cambiar el redirect a 308 permanente. La regla de `vercel.json` se deja puesta a propósito: está inerte, pero toma el relevo si algún día se quita el redirect del panel y se asigna el apex al proyecto |
| Búsquedas de Amazon a 0 desde siempre: deporte, foto y las 8 "globales" (16-nov-2026) | Con el filtro de descuento (`rh=p_n_pct-off-with-tax…`), Amazon solo responde dentro de un departamento REAL. `i=sports` (el alias real es `sporting`), `i=photo` (no existe en amazon.es) y las búsquedas sin `i=` (Royal Canin, Purina, Yamaha, Fender, HP/Epson/Brother impresora) devolvían "No hay resultados": 25 búsquedas muertas, ~200/día, sin un solo error en el log | Alias sacados del desplegable de amazon.es (`search-alias=…`): `sporting`, foto dentro de `electronics`, `pets`, `mi`, `office-products`. **Antes de añadir un departamento o marca, comprobar que devuelve tarjetas con el filtro puesto.** Ojo al probar desde fuera: Amazon frena tras ~30 peticiones seguidas y devuelve una página de 2,5 KB sin lista, que parece "0 resultados" — usar un control (nespresso en kitchen) al principio y al final |
| Decathlon 7 noches sin publicar tras cambiar de feed (10→16-ago-2026) | Al pasar de id=98 a id=107 el histórico propio **empezó de cero** (`decathlon_precios` reiniciada, la vieja en `decathlon_precios_id98_backup`). La detección exige `_MIN_DIAS_DATOS = 7` días **anteriores a hoy**, así que hasta el día 17 no hubo ni una referencia: 0 ofertas no por falta de chollos sino porque eran **imposibles de calcular**. El log decía `0 deals detectados`, indistinguible de "no hay ofertas" | Aviso explícito cuando `ref` sale vacía: días acumulados y cuántos faltan (`_dias_de_historico`). **Cambiar de feed = reiniciar el reloj**: tras un cambio así, la tienda estará muda tantos días como exija su ventana, y hay que decirlo en el log o parece una avería. Al 7º día detectó 6 ofertas (−40% a −47%) |
| Decathlon 6 días sin precios ni ofertas (26-nov→1-dic-2026) | El proveedor sirvió un XML válido pero **sin productos**; `fetch_decathlon_productos` lo daba por bueno y no volvía a pedir el feed en 23 h. Pedido a mano el 1-dic traía 77.231 productos | `total == 0` = fallo: se mantiene la caché y se reintenta en ~2 h. Mismo patrón que TD: un feed que siempre trae miles de filas con 0 filas es un error, no "no hay ofertas" |
| 469 ofertas vivas más caras que lo anunciado al acabar Black Friday (1-dic-2026) | MediaMarkt cerró su "Traca Final" a las 09:00 y su feed se bajaba **una vez al día** (05:42): el pipeline siguió publicando esa foto hasta las 19:22, y el verificador no miraba nada hasta el día 3. Igual Desigual (−60% Cibermonday) y Amazon (Cyber Monday) | `_verificar_recientes()` en api.py: lo publicado en las últimas 72 h se revisa cada 3 h con feed TD en vivo o con histórico **observado después del día de publicación** (price_history guarda la 1ª observación del día). MediaMarkt y Desigual se bajan cada 6 h (`_REFRESCO_H`) y ningún feed TD publica desde una descarga de >10 h (`_PUBLICAR_MAX_H`). Al acabar una campaña, contar con este efecto |
| Un 429 de Tradedoubler expiraba ofertas buenas como "retiradas" (1-dic-2026) | `_load_td_prices` (api.py) salía sin marcar el intento si la descarga fallaba: cada oferta volvía a pedir el feed (cientos de peticiones → más 429) y todas parecían fuera del feed, que `_check_price_expired` trata como **retirado** → expiradas | El fallo se reintenta a los 15 min (`_td_feed_cargado`) y, mientras, el precio es **desconocido**: no se expira nada. Regla: "no está en el feed" solo significa retirado si el feed se descargó bien |
| Ofertas de Desigual que llevaban a la portada (3-dic-2026): 56 de 60 vivas probadas | Dos fallos: (1) el verificador de api.py leía el id del enlace TD con `product\((\d+)-(\d+)\)` y **solo aceptaba dígitos**: Desigual, The Beauty Corner, Eureka, Braun, Tiendanimal y Suunto (ids alfanuméricos) nunca se contrastaban con el feed; el verificador abría la web, Desigual sirve su **home con un 200** para lo retirado y la oferta quedaba viva meses. (2) El feed da un enlace por **talla** (`25WWEWX31001S`): agotada esa talla, el enlace cae en la home aunque queden otras | `_TD_PID_RE` acepta cualquier id; precio de hoy con el campo rebajado en los feeds invertidos (`_TD_FEEDS_INVERTIDOS`); viva mientras quede alguna talla del modelo+color (`_TD_FAMILIA`, 12 caracteres); enlace a la ficha de modelo+color (`link_builder.desigual_sin_talla`, que abre siempre). Ojo: la comprobación por web de MediaMarkt se aplicaba a CUALQUIER tienda TD; ahora solo a MediaMarkt. **Un 200 no prueba nada**: mirar el `canonical` (la home de Desigual lo tiene en `/es_ES/`). Si Tradedoubler da 429 (el 3-dic estuvo 10 h sin dejar bajar ese feed, también al pipeline), `_td_retirado` → `_desigual_existe` lee solo los primeros ~16 KB de la ficha y mira la canonical. Desde el 3-dic pipeline y verificador comparten la descarga: `scrapers/td_cache.py` (`cache/td/<fid>.json.gz`) |
| Banner de Navidad con ofertas de hace 30-150 días ya inexistentes (3-dic-2026) | Elegía entre todas las vivas por `deal_score`, sin mirar cuándo se vio el producto por última vez: 227 de 477 en Deportes pasaban del mes, y el mismo jersey salía 4 veces | Solo sale lo publicado hace <48 h o con **prueba de vida** (`vivo_confirmado_en`: precio real de feed TD o histórico de ≤48 h), que pone `_verificar_navidad` cada 3 h sobre los candidatos. Lo que no tiene ningún precio contrastable (Esdemarca; Amazon que no hemos visto en 48 h) solo sale sus primeras 48 h |
| Ofertas vivas sin ninguna comprobación de que existieran (3-dic-2026): 9.400 de Esdemarca y cientos de Foot Locker, Padel Market, Amazon y Decathlon; el asistente de regalos recomendaba agotadas | El verificador solo sabía leer feeds TD con `product(...)` y el histórico de precios | **Prueba de vida** para todo el catálogo: el pipeline deja al leer cada feed un índice pequeño con el precio de hoy de lo publicado (`scrapers/vivas.py` → `cache/vivas/{awin,esdemarca}.json.gz`, 0 = agotado); Decathlon por su histórico (`pca=` = `model_id`). `_verificar_navidad` recorre todas las vivas cada 3 h sin abrir webs. Banner de Navidad y asistente solo enseñan lo publicado o confirmado en 48 h. Que no esté en el índice NO expira (solo queda sin confirmar); agotada según el feed, sí |
| Esdemarca: el mismo producto republicado CADA DÍA (3-dic-2026): 8.909 ofertas vivas para 764 productos; un jersey, 153 veces desde junio, siempre «Hace 1 h». El usuario veía ofertas «recién publicadas» que ya no existían | La URL del producto (= `asin`, = id del deal) lleva `utm_campaign=<fecha del día>`: cada día un id nuevo. Los otros dos filtros de duplicados (mismo título, misma familia) tampoco frenaban porque el título guardado cambia («A\|X Armani…» / «Armani - A\|X…») | `_filtrar_esdemarca` quita `utm_campaign`. `_dedup_vivas()` (api.py, cada pasada): un producto, una oferta viva (`_clave_producto`: product(fid-id), número de la URL, p= de AWIN, ASIN, pca=). Lo publicado que ya no está en el catálogo completo de Esdemarca (~65.000) o en el feed de su comercio AWIN se expira. Limpieza del 3-dic: 8.158 duplicados + 421 retirados (muestra de 12: ninguna ficha existía). **Al añadir una tienda: comprobar que el id del producto no cambia de un día a otro** |
| El scroll infinito se paraba en 48 tarjetas (3-dic-2026) | Sin filtros llegan páginas de 24, pero pasaban por el tope de la tanda de pintado (48, pensado para filtros): desde la 3ª página iban a `_gridResto` sin pintarse y, con el centinela aún a la vista, el IntersectionObserver no volvía a avisar | Página a página se pinta entera; `_seguirSiVisible()` tras cada carga o tanda: mientras el final se vea, sigue (cubre también páginas que «Ocultar expiradas» deja vacías). Probado: 359 tarjetas en 14 scrolls |
| Portátil ASUS ROG Zephyrus publicado a 80 € «antes 279,43 €» (−71%) desde /deals (7-dic-2026); llevaba una semana a 791-795 € | `_extraer_de_deals` toma el primer importe del texto de la tarjeta y el título de la primera línea larga: en /deals hay tarjetas de promoción con varios productos y precios que no son el del producto enlazado. El suelo de portátiles (180 €) buscaba «ordenador portátil»/«laptop» y el título solo decía «Portátil … Ryzen 9» | `_precio_plausible_amazon`: por debajo del 35% de la mediana de NUESTRO histórico del ASIN (30 días) no se publica, en /deals y en búsquedas (bajadas reales como Fire TV Stick 64,99→24,71 pasan). `_PC_RE`: suelo de 180 € para «portátil/ordenador» + procesador o gráfica |
| Ofertas que seguían siendo −40% expiradas por subir unos euros (7-dic-2026): 12 de 49 de Amazon esa semana (Nespresso −51%, Jabra −54%) | `_verificar_un_deal` (revisión de los días 3 y 7) expiraba ante cualquier subida >2%; las demás revisiones ya usaban `_sigue_chollo` desde el 3-dic | `_verificar_un_deal` también: si sigue siendo −40% contra el «antes», corrige el precio. **Ojo al tocar datos a mano**: `vivo_confirmado_en = precio_verificado_en` NO identifica nada (es el estado normal tras una confirmación); antes de un UPDATE masivo, guardar la lista de ids y contar en seco |
| Datos que se borraban sin dejar rastro (detectado el 7-dic-2026): las rebajas de verano de El Corte Inglés ya no existían | `price_history` de las tiendas AWIN en modo histórico se podaba a los 45 días y solo guardaba ≥100 €; republicar un producto (`INSERT OR REPLACE`) pisaba su publicación anterior (17.706 filas para ~34.900 publicaciones); no se guardaba cuándo caducaba una oferta; los cupones se borraban al salir de la API | `scrapers/archivo.py`: foto diaria comprimida de todo el feed AWIN y de cada feed TD (~3,6 MB por 950k filas) y **no se poda nada que no esté archivado**. `deal_eventos` (triggers de SQLite: publicado/precio/expirado/reactivado/borrado) + `deals_publicados.expirado_en`. Cupones: `promociones.retirada_en` en vez de DELETE. **Regla: antes de añadir un DELETE, archivar lo que se borra** |
| Los enlaces `flipazo.es/r/…` daban 404 (Threads, Telegram «Para ti», boletín, bots de Telegram y WhatsApp) (detectado el 7-dic-2026) | `/r/` solo existía en `api.flipazo.es`: `flipazo.es` redirige a `www` y en Vercel no había reescritura para `/r/` → 404 en la web | Reescritura `/r/:path*` → `api.flipazo.es/r/:path*` en `vercel.json` y `REDIRECT_BASE_URL` por defecto `https://www.flipazo.es`. Comprobar con `curl -I https://www.flipazo.es/r/<deal_id>` → 302 |
| Ofertas de Amazon con título «Precio de la oferta: 249,79 €», sin foto y un −85 % falso (6 publicadas nov-dic 2026, detectado el 9-dic) | `_extraer_de_deals` (página /deals) tomaba como título la primera línea larga del texto de la tarjeta, que a veces es el texto de accesibilidad del precio, y como descuento el primer «NN %», que en las ofertas flash es «85 % reclamado» (lo vendido). 379 € → 249,79 € es un −34 % y no debía salir | `_ETIQUETA_PRECIO_RE`: el título no puede llevar € o % ni empezar por «Precio/Oferta/Ahorra…». `_PCT_DEALS_RE` ignora «% reclamado/vendido», y con dos precios manda el descuento que sale de ellos si el leído difiere >5 puntos. Las 2 que seguían vivas, expiradas |
| Lidl integrado el 1-dic-2026 y sin una sola descarga en 8 días | Cada feed TD tiene una hora fija (`_HORA_SLOT`) y uno que nunca se había bajado solo se intentaba si un ciclo caía justo en esa hora (la de Lidl, las 6): no cayó ninguno | `_toca_feed`: un feed sin descarga previa va en la siguiente pasada. El estado vive en `.td_feeds.json`, así que no dispara todos los feeds tras un reinicio |
| ToysRus comparaba con el MÁXIMO de 30 días (visto ≥3 días) | Un juguete 5 días a 164,99 € y 3 a 299,99 € habría salido como −45 % | `_calcular_deals` usa `price_drop.referencia_de_serie` + `evaluar_bajada` (precio dominante, sin yoyó), como el resto |
| La regla de los 30 días expiró 657 ofertas y 547 seguían rebajadas en su tienda (9-dic-2026): palas Siux en Padel Market a 199 € «antes 349,95 €», la malla Bullpadel Erais, la lavadora Haier de MediaMarkt; casi todo lo primero de la web salía «expirado» | La regla («30 días a este precio y nunca al antes» = ya no es rebaja) se aplicó a TODAS las ofertas, también a las de tiendas outlet que venden siempre por debajo de su PVP. Para el usuario eso sigue siendo oferta: lo dice la tienda | Reactivadas las 547 que la foto del feed de ese día confirmaba rebajadas ≥40 % (ids en `/root/regla30_restaurar_20261209.json`). La regla solo juzga el «antes» que calculamos nosotros; el de la tienda lo juzga la tienda (`revisar_rebaja_de_tienda`). Lo que su propia tienda ya no rebaja sí expira (`expirado_motivo = 'tienda_sin_rebaja'`): 29 de MediaMarkt, comprobadas en su web (auriculares Sony a 106 € que MediaMarkt anuncia «−10 % sobre 119 €», no «antes 199 €») |
| El feed no cargaba más tarjetas y en las categorías el contador se quedaba en «400 ofertas+» (10-dic-2026) | Tres cosas: (1) con un filtro se bajaba el catálogo ENTERO para filtrarlo en el navegador (17.800 ofertas, ~90 peticiones, ~19 MB: medio minuto en el móvil); (2) mientras duraba esa descarga, `_seguirSiVisible` no pintaba la cola (`isLoading`), así que al bajar no salía nada; (3) el navegador anclaba el scroll al PIE: al añadir tarjetas encima bajaba la página para seguir enseñándolo, y el listado o se vaciaba entero de golpe o no volvía a pedir más | Dos fases: primero `/api/deals?estado=vivas` (páginas de 500) y lo expirado solo al final del scroll; la cola se pinta aunque haya descarga; red de seguridad con el evento scroll; `overflow-anchor: none` en `#js-footer`/`#js-sentinel`. Con «Ocultar expiradas» el contador usa `vivas` de `/api/deals/count`. Electrónica: de ~30 s a 1,5 s |
| Precios vigilados comparando productos distintos (10-dic-2026): la «Switch 2» de Amazon era la Switch 1 a 299 €; en MediaMarkt salía el pack con Sports Resort + NSO; los dos Galaxy Watch8 de 44 mm eran el de 40 mm; Braun 9675CC frente a 9517s | El ASIN se descubría por EAN con solo 2 palabras en común («nintendo», «switch»: el «2» no contaba) y la regex de MediaMarkt también casaba con los packs, cuyos EAN se aprendían y arrastraban a Carrefour/TodoConsolas | `vigilados._PACK` fuera de MediaMarkt, PCBox y AWIN (consola + juego/suscripción; «Game Key Card» NO es pack, es el formato del juego). `_coincide` exige los números del modelo (sueltos o pegados: «Ultra2»), los mm, LTE/BT y el mismo código de modelo (`_mismo_codigo`: HX9911≈HX9913, 9675CC≠9517s). Referencia de precio = mediana de las demás tiendas. **Al añadir un vigilado, mirar qué casa en cada tienda** |
| Logos de tienda en las tarjetas casi invisibles (10-dic-2026) | La regla de las fotos (`.deal__image-wrap img`: 100 %, 8 px de relleno, zoom) pesaba más que `.logo-tienda` y dejaba el logo de Amazon en ~36×11 px | Selector doble `.deal__image-wrap img.logo-tienda` sin relleno ni zoom; pastilla de 28 px |
| Un accesorio publicado como el aparato (10-dic-2026): «Plancha vertical Philips STE1040» a 33,99 € «antes 92,99 €» (−63 %) era un kit genérico de boquillas de aspiradora; igual un «aspirador Rowenta» a 8,99 € (filtros), un «centro de planchado Philips» (depósito antical), un «mando LG» (genérico) y una «Galaxy Tab Active 2» a 10,95 € (cristal protector) | El cruce con Amazon de MediaMarkt/Carrefour (`_buscar_precio_amazon_mas_barato`) emparejaba por código de modelo + una palabra en común, y el título de un recambio lleva las dos («Accesorios Aspiradora **para Philips STE1040**»). La oferta se quedaba el título y el «antes» del aparato con el enlace, la foto y el precio del accesorio | `_es_accesorio_de`: si antes del modelo hay «para/compatible/repuesto/recambio…» seguido, a ≤3 palabras, de la marca, el tipo o el modelo del producto de origen, no se empareja (en el producto real el «para» va detrás: «Depiladora para mujeres»). Probado con las 29 conversiones publicadas: 5 accesorios fuera, 24 buenas intactas. Las 5 vivas, expiradas con `expirado_motivo = 'accesorio_por_producto'` (ids en `/root/accesorios_amazon_20261210.json`). El log de conversión lleva ahora el ASIN: `💸 MediaMarkt→Amazon … [ASIN]` |
| Reescritura de Vercel con 404 (`/historia/:slug`, y `/blog/(.*)` llevaba roto desde siempre) (29-nov-2026) | Con `cleanUrls: true`, un `destination` terminado en `.html` no se resuelve: `/blog/no-existe` y `/historia/<slug>` daban 404. `/historia` y `/blog` "funcionaban" solo porque Vercel servía el archivo directamente, sin pasar por la reescritura | Destino **sin extensión** (`/historia`, no `/historia.html`). Ojo al comprobar: Vercel cachea el 404 en el edge (`x-vercel-cache: HIT`); probar con `?v=2` |
