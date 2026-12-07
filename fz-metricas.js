/* fz-metricas.js — visitas y clics de Flipazo (analytics/metricas.py en el servidor).
 *
 * · Cada página vista → POST /api/v (sendBeacon). Sin cookies: la sesión es un id
 *   aleatorio en sessionStorage que muere al cerrar la pestaña.
 * · Cada clic hacia fuera → se anota con QUÉ era (oferta, cupón, precio vigilado,
 *   otra web), DÓNDE estaba en la página y de dónde había llegado la visita.
 * · Los enlaces de afiliado salen con etiqueta (FZ.etiquetar), igual que hace
 *   affiliate/link_builder.etiquetar en el servidor: las dos tienen que coincidir.
 *
 * Marcar zonas: data-lugar="nombre" en un contenedor. Sin él se usa el id del
 * contenedor más cercano (js-grid, js-nav…), que también vale.
 */
(function () {
  "use strict";
  if (window.FZ) return;
  var API = "https://api.flipazo.es";
  var LOCAL = /^(localhost|127\.0\.0\.1)$/.test(location.hostname) || location.protocol === "file:";

  function ss(k, v) {
    try {
      if (v === undefined) return sessionStorage.getItem(k);
      sessionStorage.setItem(k, v);
    } catch (e) { return null; }
  }

  var ORIGENES = [
    [/(^|\.)google\./, "google"], [/(^|\.)bing\.com$/, "bing"], [/duckduckgo/, "duckduckgo"],
    [/(^|\.)yahoo\./, "yahoo"], [/ecosia/, "ecosia"], [/(threads\.net|threads\.com)$/, "threads"],
    [/instagram/, "instagram"], [/(facebook|fb\.com|fb\.me)/, "facebook"],
    [/(^|\.)(t\.co|twitter\.com|x\.com)$/, "x"], [/(^|\.)t\.me$|telegram/, "telegram"],
    [/whatsapp|wa\.me/, "whatsapp"], [/tiktok/, "tiktok"], [/youtube|youtu\.be/, "youtube"],
    [/chatgpt|openai/, "chatgpt"], [/perplexity/, "perplexity"], [/reddit/, "reddit"],
    [/linkedin|lnkd/, "linkedin"]
  ];

  function hostDe(url) {
    try { return new URL(url, location.href).hostname.replace(/^www\./, "").toLowerCase(); }
    catch (e) { return ""; }
  }

  function origenDeLlegada() {
    var utm = "";
    try { utm = (new URLSearchParams(location.search).get("utm_source") || "").toLowerCase(); } catch (e) {}
    if (utm) return utm.replace(/[^a-z0-9._-]/g, "").slice(0, 40);
    var h = hostDe(document.referrer || "");
    if (!h) return "directo";
    if (/(^|\.)flipazo\.es$/.test(h)) return "";            // navegación dentro de la web
    for (var i = 0; i < ORIGENES.length; i++) if (ORIGENES[i][0].test(h)) return ORIGENES[i][1];
    return h.slice(0, 40);
  }

  // Sesión y origen: se fijan en la primera página de la pestaña
  var sesion = ss("fz_s"), nueva = 0, origen = ss("fz_o");
  if (!sesion) {
    sesion = (Math.random().toString(36).slice(2) + Date.now().toString(36)).slice(0, 16);
    nueva = 1;
    origen = origenDeLlegada() || "directo";
    ss("fz_s", sesion); ss("fz_o", origen);
  }
  origen = origen || "directo";

  function pagina() {
    var b = document.body && document.body.getAttribute("data-pagina");
    if (b) return b;
    var p = location.pathname.replace(/\.html$/, "");
    if (p === "/" || p === "/index") return "home";
    var seg = p.split("/").filter(Boolean);
    return (seg[0] || "home").slice(0, 20);
  }

  function lugarDe(el) {
    var zona = "";
    var n = el && el.parentElement;
    while (n && n !== document.body) {
      if (n.getAttribute) {
        var dl = n.getAttribute("data-lugar");
        if (dl) { zona = dl; break; }
        if (!zona && n.id) zona = n.id;            // el más cercano, por si no hay data-lugar
      }
      n = n.parentElement;
    }
    return (pagina() + ":" + (zona || "pagina")).slice(0, 60);
  }

  var ETQ = /[^A-Za-z0-9._-]+/g;
  function etq(s, n) { return String(s || "").replace(ETQ, "-").replace(/^-+|-+$/g, "").slice(0, n); }

  // Igual que affiliate/link_builder.etiquetar (AWIN clickref, Tradedoubler epi)
  function etiquetar(url, canal, lugar, ref) {
    if (!url) return url;
    var c = etq(canal, 20) || "web", l = etq(lugar, 50), r = etq(ref, 40);
    try {
      if (url.indexOf("awin1.com/") > -1) {
        if (url.indexOf("clickref=") > -1) return url;
        return url + (url.indexOf("?") > -1 ? "&" : "?") + "clickref=" + c +
          (l ? "&clickref2=" + l : "") + (r ? "&clickref3=" + r : "");
      }
      if (url.indexOf("tradedoubler.com/") > -1) {
        if (url.indexOf("epi(") > -1 || url.indexOf("epi=") > -1) return url;
        var e1 = l ? c + "." + l : c;
        if (url.indexOf("click?") > -1 && url.indexOf("url(") > -1)
          return url.replace("url(", "epi(" + e1 + ")" + (r ? "epi2(" + r + ")" : "") + "url(");
        if (url.indexOf("&url=") > -1)
          return url.replace("&url=", "&epi=" + e1 + (r ? "&epi2=" + r : "") + "&url=");
        return url + (url.indexOf("?") > -1 ? "&" : "?") + "epi=" + e1 + (r ? "&epi2=" + r : "");
      }
    } catch (e) {}
    return url;
  }

  function qs(lugar) {
    return "&lugar=" + encodeURIComponent(lugar) + "&o=" + encodeURIComponent(origen) +
      "&s=" + encodeURIComponent(sesion);
  }

  function ping(url) {
    if (LOCAL) return;
    try { fetch(url, { keepalive: true, mode: "no-cors", credentials: "include" }); } catch (e) {}
  }

  var R_PROPIO = /^https?:\/\/((www|api)\.)?flipazo\.es\/r\//;

  function alPinchar(e) {
    if (e.type === "auxclick" && e.button !== 1) return;     // solo clic central
    var a = e.target && e.target.closest && e.target.closest("a[href]");
    if (!a || a.getAttribute("data-fz-hecho") === "1") return;
    var href = a.href || "";
    if (!/^https?:/.test(href)) return;
    var lugar = lugarDe(a);
    var deal = a.getAttribute("data-track"), promo = a.getAttribute("data-promo");
    try {
      if (R_PROPIO.test(href)) {
        // Redirect propio (/r/…): el servidor cuenta el clic; le añadimos dónde y de dónde
        if (!/[?&]s=/.test(href)) {
          a.href = href + (href.indexOf("?") > -1 ? "&" : "?") +
            (/[?&]lugar=/.test(href) ? "" : "lugar=" + encodeURIComponent(lugar) + "&") +
            "o=" + encodeURIComponent(origen) + "&s=" + encodeURIComponent(sesion);
        }
      } else if (deal) {
        ping(API + "/r/" + encodeURIComponent(deal) + "?canal=web&beacon=1" + qs(lugar));
        a.href = etiquetar(href, "web", lugar, deal.slice(0, 12));
      } else if (promo) {
        ping(API + "/r/c/" + encodeURIComponent(promo) + "?canal=web&beacon=1" + qs(lugar));
        a.href = etiquetar(href, "web", lugar, "c" + promo);
      } else {
        var h = hostDe(href);
        if (h && !/(^|\.)flipazo\.es$/.test(h))
          ping(API + "/r/x/" + encodeURIComponent(h) + "?canal=web" + qs(lugar));
        else return;
      }
      a.setAttribute("data-fz-hecho", "1");
      setTimeout(function () { a.removeAttribute("data-fz-hecho"); }, 1500);
    } catch (err) {}
  }
  document.addEventListener("click", alPinchar, true);
  document.addEventListener("auxclick", alPinchar, true);

  // Página vista
  if (!LOCAL) {
    try {
      var datos = JSON.stringify({ p: location.pathname, o: origen, s: sesion, n: nueva,
                                   r: hostDe(document.referrer || "") });
      var ok = navigator.sendBeacon &&
        navigator.sendBeacon(API + "/api/v", new Blob([datos], { type: "text/plain" }));
      if (!ok) fetch(API + "/api/v", { method: "POST", body: datos, keepalive: true, mode: "no-cors",
                                       credentials: "include", headers: { "Content-Type": "text/plain" } });
    } catch (e) {}
  }

  window.FZ = { sesion: sesion, origen: origen, etiquetar: etiquetar, lugarDe: lugarDe };
})();
