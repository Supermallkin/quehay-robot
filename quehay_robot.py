#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Robot de Qué Hay.

Lee sitios y noticias públicas de Guaymas, Empalme y San Carlos, le pide a DeepSeek que
saque los eventos (qué, cuándo, dónde, cuánto) y deja el resultado en data/eventos.json
para que la app Qué Hay lo descargue ya armado.

Reglas contra inventos (las mismas de la app):
  - cada evento debe citar las palabras del texto que dicen cuándo es, y esa cita debe existir;
  - el costo solo se acepta si el texto lo dice;
  - sin día concreto no hay evento.

Sin la variable DEEPSEEK_API_KEY no puede leer textos nuevos: solo limpia los eventos que ya pasaron.
"""
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

AQUI = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(AQUI, "data")

LLAVE = os.environ.get("DEEPSEEK_API_KEY", "").strip()
MODELO = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
MAX_IA = int(os.environ.get("MAX_IA", "140"))            # tope de consultas a la IA por corrida
MINUTOS_MAX = int(os.environ.get("MINUTOS_MAX", "20"))   # pasado este tiempo ya no se empiezan consultas
SOLO = [x for x in os.environ.get("SOLO", "").split(",") if x]   # para pruebas: ids de fuentes
INICIO = time.time()

ZONA = dt.timezone(dt.timedelta(hours=-7))               # Sonora no cambia de horario
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "Accept-Language": "es-MX,es;q=0.9,en;q=0.6"}

usos_ia = 0
consumo = {"entrada": 0, "salida": 0}
errores = []
fallidos = {}                                              # textos que la IA no pudo leer: cuántas veces se intentó

PALABRAS_EVENTO = ("kerm%C3%A9s+OR+festival+OR+bazar+OR+concierto+OR+posada+OR+feria+OR+desfile+OR+invitan")


def _google(q):
    return (f"https://news.google.com/rss/search?q={q}+({PALABRAS_EVENTO})+when:14d"
            "&hl=es-419&gl=MX&ceid=MX:es-419")


def _bing(q):
    return (f"https://www.bing.com/news/search?q={q}+(kerm%C3%A9s+OR+festival+OR+bazar+OR+concierto+OR+posada"
            "+OR+feria+OR+desfile)&format=rss&setlang=es-MX&cc=MX")


# tipo: "pagina" (sitio con lista de eventos), "rss" (noticias con texto completo),
#       "titulares" (solo titulares), "rss_enlaces" (titulares cuyo enlace sí se puede abrir)
FUENTES = [
    {"id": "wusc-eventos", "nombre": "What's Up San Carlos", "tipo": "pagina", "ciudad": "San Carlos",
     "url": "https://whatsupsancarlos.com/events-san-carlos/",
     "saltar": r"previous.season reference"},     # listas de la temporada pasada: no son fechas vigentes
    {"id": "wusc-boletin", "nombre": "What's Up San Carlos (boletín semanal)", "tipo": "pagina", "ciudad": "San Carlos",
     "url": "https://whatsupsancarlos.com/newsletter"},
    {"id": "tribuna", "nombre": "Tribuna", "tipo": "rss", "ciudad": "",
     "url": "https://tribuna.com.mx/seccion/sonora/guaymas/feed/"},
    {"id": "expreso", "nombre": "Expreso", "tipo": "rss", "ciudad": "", "solo_zona": True,
     "url": "https://www.expreso.com.mx/feed/noticias.xml"},
    {"id": "imparcial", "nombre": "El Imparcial", "tipo": "rss", "ciudad": "", "solo_zona": True,
     "url": "https://www.elimparcial.com/rss/feed.xml"},
    {"id": "gn-guaymas", "nombre": "Noticias de Guaymas", "tipo": "titulares", "ciudad": "", "url": _google("Guaymas")},
    {"id": "gn-empalme", "nombre": "Noticias de Empalme", "tipo": "titulares", "ciudad": "",
     "url": _google("Empalme+Sonora")},
    {"id": "gn-sancarlos", "nombre": "Noticias de San Carlos", "tipo": "titulares", "ciudad": "",
     "url": _google("%22San+Carlos%22+Sonora")},
    {"id": "bing-guaymas", "nombre": "Más noticias de Guaymas", "tipo": "rss_enlaces", "ciudad": "",
     "url": _bing("Guaymas")},
    {"id": "bing-empalme", "nombre": "Más noticias de Empalme", "tipo": "rss_enlaces", "ciudad": "",
     "url": _bing("Empalme+Sonora")},
    {"id": "bing-sancarlos", "nombre": "Más noticias de San Carlos", "tipo": "rss_enlaces", "ciudad": "",
     "url": _bing("%22San+Carlos%22+Sonora")},
]

RE_EVENTO = re.compile(r"kerm|festival|bazar|concierto|posada|feria|desfile|carrera|torneo|expo|teatro|taller|tianguis|"
                       r"verbena|baile|invita|celebra|evento|cine|carnaval|fiesta|presentaci|inaugura|rifa|venta|show|"
                       r"tocada|market|parade|tournament|party|callejoneada|rodada|pastorela|concurso|exhibici", re.I)
RE_ZONA = re.compile(r"guaymas|empalme|san carlos|miramar|tetakawi", re.I)
CATEGORIAS = {"Fiesta", "Música", "Comida", "Cultura", "Deporte", "Venta", "Familiar", "Otro"}


# ---------------------------------------------------------------- utilidades
def log(*a):
    print(*a, flush=True)


def hoy():
    return dt.datetime.now(ZONA).date()


def ahora_ms():
    return int(time.time() * 1000)


def bajar(url, intentos=2, tope=3_000_000, timeout=30):
    ultimo = None
    for i in range(intentos):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                crudo = r.read(tope)
                cs = r.headers.get_content_charset() or "utf-8"
            try:
                return crudo.decode(cs, "replace")
            except LookupError:
                return crudo.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            ultimo = Exception(f"El sitio respondió {e.code}")
            if e.code in (401, 403, 404, 410):
                break
        except Exception as e:  # noqa
            ultimo = e
        time.sleep(3 * (i + 1))
    raise Exception(str(ultimo)[:120])


def leer(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return defecto


def guardar(ruta, obj):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    nuevo = json.dumps(obj, ensure_ascii=False, indent=1)
    try:
        with open(ruta, encoding="utf-8") as f:
            if f.read() == nuevo:
                return False
    except Exception:
        pass
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(nuevo)
    return True


def hash8(s):
    """Igual que TextTools.hash de la app: así un evento tiene el mismo id lo encuentre quien lo encuentre."""
    return hashlib.sha1(s.lower().encode("utf-8")).hexdigest()[:16]


def norm(s):
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def html_a_lineas(h):
    """HTML -> renglones legibles. Los títulos quedan marcados con '## ' para dar contexto."""
    h = re.sub(r"(?is)<!--.*?-->", " ", h)
    h = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header|form|iframe|select)\b.*?</\1>", "\n", h)
    h = re.sub(r"(?i)<h[1-6][^>]*>", "\n## ", h)
    h = re.sub(r"(?i)<(br|/p|/div|/li|/h[1-6]|/tr|/article|/section|/blockquote|/td|/th|hr)[^>]*>", "\n", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    h = html.unescape(h)
    crudo = [re.sub(r"[\s\u00a0]+", " ", l).strip() for l in h.split("\n")]
    crudo = [l for l in crudo if l and l != "##"]
    # une renglones muy cortos ("Dec", "4") con el siguiente para no perder días ni horas
    sal, pend = [], ""
    for l in crudo:
        cur = l if not pend else pend + " " + l
        if len(cur) <= 8:
            pend = cur
        else:
            sal.append(cur)
            pend = ""
    if len(pend) >= 3:
        sal.append(pend)
    return sal


# ---------------------------------------------------------------- feeds
def _tag(bloque, nombre):
    m = re.search(r"(?is)<" + nombre + r"\b[^>]*>(.*?)</" + nombre + ">", bloque)
    if not m:
        return ""
    return re.sub(r"(?s)<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1)).strip()


def _dia(crudo):
    r = (crudo or "").strip()
    if not r:
        return ""
    m = re.search(r"\d{4}-\d{2}-\d{2}", r)
    if m:
        return m.group(0)
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(r).astimezone(ZONA).date().isoformat()
    except Exception:
        return ""


def parece_feed(cuerpo):
    cab = cuerpo[:600].lower()
    return "<rss" in cab or "<feed" in cab or "<rdf:rdf" in cab


def leer_feed(xml):
    sal = []
    for m in re.finditer(r"(?is)<(item|entry)\b.*?</\1>", xml):
        b = m.group(0)
        titulo = re.sub(r"<[^>]+>", "", html.unescape(_tag(b, "title"))).strip()
        enlace = _tag(b, "link")
        if not enlace:
            mm = re.search(r'(?i)<link[^>]*href="([^"]+)"', b)
            enlace = mm.group(1) if mm else ""
        cuerpo = max([_tag(b, "content:encoded"), _tag(b, "content"), _tag(b, "description"), _tag(b, "summary")], key=len)
        texto = "\n".join(html_a_lineas(html.unescape(cuerpo)))
        fecha = _dia(next((x for x in [_tag(b, "pubDate"), _tag(b, "published"), _tag(b, "updated"), _tag(b, "dc:date")]
                           if x), ""))
        medio = re.sub(r"<[^>]+>", "", html.unescape(_tag(b, "News:Source") or _tag(b, "source"))).strip()
        sal.append({"titulo": titulo, "enlace": html.unescape(enlace.strip()), "texto": texto, "fecha": fecha,
                    "medio": medio})
    return sal


def dominio(url):
    try:
        return urllib.parse.urlparse(url).netloc.replace("www.", "")
    except Exception:
        return ""


def enlace_real(enlace):
    """Bing envuelve el enlace de la noticia; aquí se saca el de verdad."""
    m = re.search(r"[?&]url=([^&]+)", enlace)
    return urllib.parse.unquote(m.group(1)) if m and "bing.com" in enlace else enlace


# ---------------------------------------------------------------- IA
def puede_ia():
    return bool(LLAVE) and usos_ia < MAX_IA and (time.time() - INICIO) < MINUTOS_MAX * 60


def ia(sistema, usuario, max_tokens=4000):
    """Devuelve un dict (JSON de la IA) o None."""
    global usos_ia
    if not puede_ia():
        return None
    usos_ia += 1
    cuerpo = json.dumps({
        "model": MODELO,
        "messages": [{"role": "system", "content": sistema}, {"role": "user", "content": usuario}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }).encode("utf-8")
    motivo = ""
    for intento in range(2):
        try:
            req = urllib.request.Request(
                "https://api.deepseek.com/chat/completions", data=cuerpo,
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + LLAVE})
            with urllib.request.urlopen(req, timeout=180) as r:
                resp = json.loads(r.read().decode("utf-8"))
            u = resp.get("usage") or {}
            consumo["entrada"] += u.get("prompt_tokens", 0)
            consumo["salida"] += u.get("completion_tokens", 0)
            ch = resp["choices"][0]
            txt = (ch.get("message") or {}).get("content") or ""
            m = re.search(r"\{.*\}", txt, re.S)
            if not m:
                return _falla("respuesta vacía (%s)" % ch.get("finish_reason"))
            try:
                return json.loads(m.group(0))
            except Exception:
                rescatados = rescatar(txt)                  # respuesta cortada: se aprovecha lo que llegó completo
                if rescatados:
                    return {"eventos": rescatados}
                return _falla("JSON cortado (%s)" % ch.get("finish_reason"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 402):
                errores.append("DeepSeek rechazó la llave o no hay saldo (código %d)" % e.code)
                usos_ia = MAX_IA
                return None
            motivo = "código %d" % e.code
            if e.code == 400:
                return _falla(motivo)
            time.sleep(6 * (intento + 1))
        except Exception as ex:  # noqa
            motivo = type(ex).__name__ + " " + str(ex)[:80]
            time.sleep(6 * (intento + 1))
    return _falla(motivo)


def rescatar(txt):
    """Saca los objetos completos de un arreglo JSON que llegó cortado."""
    i = txt.find("[")
    if i < 0:
        return []
    sal, nivel, ini, en_cadena, escape = [], 0, -1, False, False
    for k in range(i + 1, len(txt)):
        c = txt[k]
        if en_cadena:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                en_cadena = False
            continue
        if c == '"':
            en_cadena = True
        elif c == "{":
            if nivel == 0:
                ini = k
            nivel += 1
        elif c == "}":
            nivel -= 1
            if nivel == 0 and ini >= 0:
                try:
                    sal.append(json.loads(txt[ini:k + 1]))
                except Exception:
                    pass
                ini = -1
    return sal


def _falla(motivo):
    errores.append("IA: " + motivo)
    return None


DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre"]


def texto_hoy(d):
    cal = ", ".join(f"{DIAS[(d + dt.timedelta(days=i)).weekday()]} = {d + dt.timedelta(days=i)}" for i in range(1, 10))
    return (f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year} ({d}).\n"
            f"Calendario de los próximos días: {cal}")


REGLAS = """Eres un asistente que encuentra EVENTOS a los que la gente puede asistir (kermeses, bazares, ventas, conciertos, música en vivo, ferias, posadas, festivales, carreras, torneos, talleres, cine, teatro, desfiles, fiestas, exposiciones) en Guaymas, Empalme y San Carlos, Sonora, México.
Devuelve SOLO un objeto JSON con esta forma: {"eventos": [ ... ]}. Cada evento es un objeto con estas claves:
"titulo": nombre corto del evento, en español.
"fecha": día de inicio en formato AAAA-MM-DD.
"fecha_fin": último día en formato AAAA-MM-DD si dura varios días; si no, "".
"hora": hora como aparece (ej. "5:00 pm", "9:00 am a 2:00 pm"); si no se sabe, "".
"lugar": solo el nombre del lugar (ej. "Plaza de los Tres Presidentes", "La Palapa Griega"); si no se sabe, "".
"direccion": calle, número, colonia o referencia para llegar, solo si el texto la dice; si no, "".
"ciudad": una de "Guaymas", "Empalme", "San Carlos" u "Otra".
"costo": precio solo si el texto lo dice (ej. "300 pesos", "Gratis"); si el texto no lo dice, "".
"resumen": una o dos frases en español que digan qué es y qué habrá. No inventes datos.
"categoria": una de "Fiesta", "Música", "Comida", "Cultura", "Deporte", "Venta", "Familiar", "Otro".
"evidencia": copia tal cual las palabras del texto que dicen CUÁNDO es (ej. "sábado 12 de diciembre", "este viernes 8 pm", "Dec 19"). Si el texto no dice cuándo, no es un evento: no lo incluyas.

Reglas:
- Incluye solo eventos con día concreto que ocurran hoy o después. Nunca uses la fecha de hoy solo porque no hay otra. Si el texto no dice el año, es el más cercano hacia adelante.
- Si algo se repite cada semana (ej. "todos los sábados"), incluye solo la próxima fecha.
- NO son eventos: reseñas o fotos de algo que ya pasó, noticias, accidentes, política, trámites, juntas, horarios y promociones permanentes de negocios, menús, misas y clases de rutina, días festivos sin actividad, ni frases generales como "actividades" o "te esperamos".
- La descripción, el lema, la ubicación o los datos de contacto de una página o negocio no son un evento.
- Las fechas del calendario por sí solas (Día de las Madres, Halloween, Día de Acción de Gracias, San Patricio, Semana Santa, Fiestas Patrias, Navidad) NO son eventos, ni tampoco avisos generales como "habrá cenas en varios restaurantes". Solo cuentan si el texto anuncia un acto concreto con su lugar u organizador.
- Ciudad: San Carlos (Nuevo Guaymas) es una comunidad turística junto a Guaymas; aquí cuenta como ciudad aparte. Son de San Carlos lugares como la Marina San Carlos, el mirador, playa Algodones o el cerro Tetakawi. Son de Guaymas el malecón turístico, la Plaza de los Tres Presidentes, la Plaza 13 de Julio, el Auditorio Cívico Fray Ivo Toneck y Miramar. Si el evento es en otro municipio (Hermosillo, Ciudad Obregón, Álamos...), pon "Otra".
- Si el texto está en inglés, traduce título y resumen al español; la "evidencia" se copia en el idioma original.
- Si no hay ningún evento, devuelve {"eventos": []}."""


def pista_ciudad(ciudad):
    return "" if not ciudad else (f'\nEsta fuente es de {ciudad}: si el texto no dice en qué ciudad es el evento, '
                                  f'usa "{ciudad}".')


def consulta_texto(d, fuente, texto, ciudad=""):
    return REGLAS + pista_ciudad(ciudad), f"Hoy es {texto_hoy(d)}\nFuente: {fuente}\n\nTEXTO:\n{texto}"


def consulta_titulares(d, fuente, texto):
    extra = ('\nAdemás agrega "ref": el número entre corchetes del titular de donde salió el evento.\n'
             "Cada renglón es el titular de una noticia con su fecha de publicación; úsala para entender "
             '"este sábado" o "mañana". Ignora los titulares que no anuncian un evento al que se pueda asistir.')
    return REGLAS + extra, f"Hoy es {texto_hoy(d)}\nFuente: {fuente}\n\nTITULARES:\n{texto}"


# ---------------------------------------------------------------- validación (igual que en la app)
RE_FECHA = re.compile(r"\d{4}-\d{2}-\d{2}")
RE_CUANDO = re.compile(r"\d|lunes|martes|miercoles|jueves|viernes|sabado|domingo|hoy|manana|noche|monday|tuesday|"
                       r"wednesday|thursday|friday|saturday|sunday|today|tomorrow|tonight")
RE_GRATIS = re.compile(r"grat|libre|sin costo|free|no cover|sin cover")
RE_VACIO = re.compile(r"^(no (se )?(especific|sabe|indic|disponible|aplica|mencion)\w*.*|n/?a|desconocid[oa]|"
                      r"sin (dato|informaci[oó]n).*|not (listed|specified).*|null|none|tbd|-+)$", re.I)
PARAR = {"para", "desde", "hasta", "entre", "sobre", "este", "esta", "gran", "edicion", "anual", "guaymas", "empalme",
         "carlos", "sonora", "evento"}


def limpio(s):
    s = str(s or "").strip()
    return "" if RE_VACIO.match(s) else s


def elegir_ciudad(cruda, contexto):
    n, c = norm(cruda), norm(contexto)

    def pick(s):
        if "san carlos" in s:
            return "San Carlos"
        if "empalme" in s:
            return "Empalme"
        if "guaymas" in s:
            return "Guaymas"
        return None
    p = pick(n)
    if p:
        return p
    if n == "otra" or not n:
        return pick(c) or ("Otra" if n == "otra" else "")
    return "Otra"


def costo_valido(c, fuente_norm):
    if not c or not fuente_norm:
        return c
    n = norm(c)
    if RE_GRATIS.search(n):
        return c if RE_GRATIS.search(fuente_norm) else ""
    nums = re.findall(r"\d+", n)
    return c if nums and all(x in fuente_norm for x in nums) else ""


def clave(e):
    palabras = " ".join(sorted(w for w in norm(e.get("titulo", "")).split(" ") if len(w) > 3)[:4])
    return (e.get("fecha") or "") + "|" + palabras


def _tokens(s):
    return {w for w in norm(s).split(" ") if len(w) > 3 and w not in PARAR}


RE_HORA = re.compile(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?")
RELLENO_LUGAR = {"restaurant", "restaurante", "bar", "bistro", "grill", "cocina", "gallery", "galeria", "the", "and",
                 "del", "los", "las", "club", "hotel", "plaza", "san", "carlos", "guaymas", "empalme", "sonora"}
RELLENO_TITULO = PARAR | {"vivo", "live", "band", "banda", "noche", "musica", "show", "cena", "cenas", "celebracion",
                          "celebraciones", "fiesta", "navidad", "nochebuena", "especial", "duo", "trio", "with"}


def arreglar_hora(h):
    """Deja las horas con el mismo formato: "5:00 pm a 8:00 pm"."""
    h = re.sub(r"\s+", " ", str(h or "")).strip()
    if not h or not re.search(r"\d", h):
        return h
    h = re.sub(r"(?i)\b([ap])\.?\s?m\.?(?![a-z])", lambda m: m.group(1).lower() + "m", h)
    h = re.sub(r"(?i)(\d)\s*(am|pm)\b", r"\1 \2", h)
    h = re.sub(r"\s*[–—-]\s*|\s+(?:to|hasta)\s+", " a ", h)
    return h


def minuto_inicio(h):
    """Minuto del día en que empieza, o -1 si no se sabe."""
    t = norm(h)
    m = RE_HORA.search(t)
    if not m:
        return -1
    hh, mm, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if not ap:                                              # "6:00 a 9:00 pm": la tarde vale para las dos
        m2 = re.search(r"\b(am|pm)\b", t)
        ap = m2.group(1) if m2 else ""
    if ap == "pm" and hh < 12:
        hh += 12
    if ap == "am" and hh == 12:
        hh = 0
    return hh * 60 + mm if hh < 24 and mm < 60 else -1


def _lugar(s):
    return {w for w in norm(s).split(" ") if len(w) > 2 and w not in RELLENO_LUGAR}


def lugar_parecido(a, b):
    la, lb = _lugar(a), _lugar(b)
    if not la or not lb:
        return False
    inter = len(la & lb)
    return inter > 0 and (inter == min(len(la), len(lb)) or inter / len(la | lb) >= 0.5)


def mismo(a, b):
    """¿Son el mismo evento visto en dos fuentes (o dos veces en la misma)?"""
    if a.get("fecha") != b.get("fecha"):
        return False
    if clave(a) == clave(b):
        return True
    ta, tb = _tokens(a.get("titulo", "")), _tokens(b.get("titulo", ""))
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    j = inter / (len(ta) + len(tb) - inter)
    if j >= 0.6:
        return True
    if inter >= 2 and inter == min(len(ta), len(tb)):
        return True
    if not lugar_parecido(a.get("lugar", ""), b.get("lugar", "")):
        return False
    # mismo día y mismo lugar: es el mismo si además comparte un nombre propio y no empieza a otra hora
    if not (ta - RELLENO_TITULO) & (tb - RELLENO_TITULO):
        return False
    ha, hb = minuto_inicio(a.get("hora", "")), minuto_inicio(b.get("hora", ""))
    return ha < 0 or hb < 0 or ha == hb


RE_FESTIVO = re.compile(r"dia de (la|las) madres?|dia del padre|halloween|accion de gracias|thanksgiving|san patricio|"
                        r"4 de julio|semana santa|dia de (los )?muertos|independencia|fiestas patrias|san valentin|"
                        r"nochebuena|navidad|ano nuevo|fin de ano|super bowl")
RE_LUGAR_VAGO = re.compile(r"^(restaurantes|varios|varias|diversos|negocios|bares|san carlos|guaymas|empalme|sonora)\b")


def es_generico(e):
    """Una fecha del calendario sin hora ni lugar concreto no es un evento al que se pueda ir."""
    lugar = norm(e.get("lugar", ""))
    vago = not lugar or bool(RE_LUGAR_VAGO.search(lugar))
    return vago and minuto_inicio(e.get("hora", "")) < 0 and bool(RE_FESTIVO.search(norm(e.get("titulo", ""))))


RE_DIA_MES = re.compile(r"lunes|martes|miercoles|jueves|viernes|sabado|domingo|monday|tuesday|wednesday|thursday|friday|"
                        r"saturday|sunday|enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|"
                        r"diciembre|january|february|march|april|june|july|august|september|october|november|december")


def cita_real(evid, src):
    """Los números, días de la semana y meses de la cita tienen que estar en el texto original."""
    for num in re.findall(r"\d+", evid):
        if not re.search(r"(?<!\d)" + num + r"(?!\d)", src):
            return False
    return all(m in src for m in RE_DIA_MES.findall(evid))


def validar(resp, texto, fuente, url, ciudad_fuente="", enlaces=None, medios=None):
    """Convierte la respuesta de la IA en eventos válidos. Descarta lo que no tenga sustento en el texto."""
    arr = (resp or {}).get("eventos")
    if not isinstance(arr, list):
        return []
    d = hoy()
    src = norm(texto)
    src_tokens = set(src.split(" "))
    sal = []
    for o in arr:
        if not isinstance(o, dict):
            continue
        titulo = str(o.get("titulo") or "").strip()[:120]
        if len(titulo) < 3:
            continue
        evid = norm(str(o.get("evidencia") or ""))
        if not RE_CUANDO.search(evid):
            continue                                        # no citó cuándo
        tk = [t for t in evid.split(" ") if len(t) >= 2]
        if src and sum(1 for t in tk if t in src_tokens) * 2 < len(tk):
            continue                                        # la cita no está en el texto: inventado
        if src and not cita_real(evid, src):
            continue                                        # el día o el número de la cita no aparece en el texto
        m = RE_FECHA.search(str(o.get("fecha") or ""))
        fecha = m.group(0) if m else ""
        m = RE_FECHA.search(str(o.get("fecha_fin") or ""))
        fin = m.group(0) if m else ""
        try:
            f = dt.date.fromisoformat(fecha)
        except Exception:
            continue                                        # sin día concreto no hay evento
        try:
            ff = dt.date.fromisoformat(fin)
        except Exception:
            ff = None
        if ff is None or ff < f:
            fin, ff = "", None
        ultimo = ff or f
        if ultimo < d or f > d + dt.timedelta(days=400):
            continue                                        # ya pasó o fecha absurda
        if ff and (ff - f).days > 120:
            continue                                        # "eventos" que duran meses suelen ser exposiciones fijas
        lugar = limpio(o.get("lugar"))[:140]
        direc = limpio(o.get("direccion"))[:160]
        resumen = str(o.get("resumen") or "").strip()[:400]
        ciudad = elegir_ciudad(str(o.get("ciudad") or ""), f"{lugar} {direc} {titulo}")
        if ciudad_fuente and ciudad != ciudad_fuente:
            propio = norm(f"{titulo} {lugar} {direc} {resumen}")
            if not ciudad or (ciudad != "Otra" and norm(ciudad) not in propio):
                ciudad = ciudad_fuente
        if ciudad == "Otra" or not ciudad:
            continue
        if norm(lugar) == norm(ciudad):
            lugar = ""
        if norm(direc) in (norm(lugar), norm(ciudad)):
            direc = ""
        cat = str(o.get("categoria") or "").strip()
        if cat not in CATEGORIAS:
            cat = "Otro"
        e = {"titulo": titulo, "fecha": fecha, "fecha_fin": fin, "hora": arreglar_hora(limpio(o.get("hora")))[:40],
             "lugar": lugar,
             "direccion": direc, "ciudad": ciudad, "costo": costo_valido(limpio(o.get("costo"))[:80], src),
             "resumen": resumen, "evidencia": str(o.get("evidencia") or "").strip()[:120], "categoria": cat,
             "fuente": fuente, "url": url}
        if enlaces:
            mref = re.search(r"\d+", str(o.get("ref") or ""))
            ref = int(mref.group(0)) if mref else 0
            if 1 <= ref <= len(enlaces):
                e["url"] = enlaces[ref - 1]
                if medios and medios[ref - 1]:
                    e["fuente"] = medios[ref - 1]
        if es_generico(e):
            continue
        e["id"] = hash8(clave(e))
        sal.append(e)
    return sal


# ---------------------------------------------------------------- lectura de fuentes
def rendirse(clave_texto):
    """Un texto que falla 3 veces ya no se vuelve a mandar (para no gastar saldo en vano)."""
    fallidos[clave_texto] = fallidos.get(clave_texto, 0) + 1
    return fallidos[clave_texto] >= 3


def trozos_de_pagina(lineas, vistos, max_chars=4500):
    """Arma trozos con los renglones nuevos y algo de contexto alrededor. Devuelve [(texto, [hashes])]."""
    hs = [hash8(l) for l in lineas]
    nuevos = [i for i, x in enumerate(hs) if x not in vistos]
    if not nuevos:
        return []
    ventanas = []
    for i in nuevos:
        a, b = max(0, i - 3), min(len(lineas), i + 6)
        if ventanas and a <= ventanas[-1][1]:
            ventanas[-1][1] = max(ventanas[-1][1], b)
        else:
            ventanas.append([a, b])
    re_seccion = re.compile(r"20\d\d|" + "|".join(MESES) + r"|january|february|march|april|may|june|july|august|"
                            r"september|october|november|december|week|semana", re.I)
    piezas = []
    for a, b in ventanas:
        encabezado = ""
        for j in range(a - 1, -1, -1):
            if lineas[j].startswith("## ") and re_seccion.search(lineas[j]):
                encabezado = lineas[j] + "\n"
                break
        piezas.append((encabezado + "\n".join(lineas[a:b]), [hs[i] for i in range(a, b)]))
    trozos, txt, marcas = [], "", []
    for t, m in piezas:
        while len(t) > max_chars:                           # una ventana enorme se parte
            corte = t.rfind("\n", 0, max_chars)
            corte = corte if corte > 1000 else max_chars
            trozos.append((t[:corte], []))
            t = t[corte:]
        if txt and len(txt) + len(t) + 2 > max_chars:
            trozos.append((txt, marcas))
            txt, marcas = "", []
        txt = (txt + "\n\n" + t) if txt else t
        marcas = marcas + m
    if txt:
        trozos.append((txt, marcas))
    # los renglones de las ventanas partidas se marcan con el último trozo
    return trozos


def procesar_fuente(f, vistos):
    """Lee una fuente y devuelve (eventos, cuántos textos nuevos leyó la IA)."""
    d = hoy()
    cuerpo = bajar(f["url"])
    eventos, leidos = [], 0
    if f["tipo"] == "pagina":
        lineas = html_a_lineas(cuerpo)
        if len(lineas) < 3:
            raise Exception("La página no trae texto legible")
        if f.get("saltar"):                                 # quita secciones que no son eventos vigentes
            limpias, saltando = [], False
            for l in lineas:
                if re.search(f["saltar"], l, re.I):
                    saltando = True
                elif l.startswith("## "):
                    saltando = False
                if not saltando:
                    limpias.append(l)
            lineas = limpias
        for texto, marcas in trozos_de_pagina(lineas, vistos)[:40]:
            if len(texto) < 40:
                vistos.update(marcas)
                continue
            if not puede_ia():
                break
            s, u = consulta_texto(d, f["nombre"], texto, f.get("ciudad", ""))
            r = ia(s, u)
            if r is None:                                   # se reintenta en la siguiente corrida (máximo 3 veces)
                if rendirse(hash8(texto)):
                    vistos.update(marcas)
                continue
            leidos += 1
            vistos.update(marcas)
            eventos += validar(r, texto, f["nombre"], f["url"], f.get("ciudad", ""))
        return eventos, leidos

    if not parece_feed(cuerpo):
        raise Exception("No llegó un feed de noticias")
    entradas = leer_feed(cuerpo)
    if not entradas:
        raise Exception("El feed llegó vacío")

    if f["tipo"] == "titulares":
        frescos = []
        for en in entradas[:80]:
            h = hash8("t|" + en["titulo"])
            if h in vistos:
                continue
            if not RE_ZONA.search(en["titulo"]) or not RE_EVENTO.search(en["titulo"]):
                vistos.add(h)
                continue
            frescos.append((h, en))
        for k in range(0, len(frescos), 15):
            grupo = frescos[k:k + 15]
            if not puede_ia():
                break
            texto = "\n".join(f"[{n + 1}] (publicado {en['fecha'] or 'hace poco'}) {en['titulo']}"
                              for n, (_, en) in enumerate(grupo))
            s, u = consulta_titulares(d, f["nombre"], texto)
            r = ia(s, u, 1800)
            if r is None:
                if rendirse(hash8(texto)):
                    vistos.update(h for h, _ in grupo)
                continue
            leidos += 1
            vistos.update(h for h, _ in grupo)
            eventos += validar(r, texto, f["nombre"], f["url"], "", [en["enlace"] for _, en in grupo],
                               [en["medio"] for _, en in grupo])
        return eventos, leidos

    # rss y rss_enlaces: una noticia por consulta, para que cada evento lleve su enlace exacto
    for en in entradas[:60]:
        h = hash8("n|" + (en["titulo"] or en["enlace"]))
        if h in vistos:
            continue
        cabeza = en["titulo"] + " " + en["texto"][:800]
        if not RE_EVENTO.search(cabeza) or (f.get("solo_zona") and not RE_ZONA.search(cabeza)) \
                or (f["tipo"] == "rss_enlaces" and not RE_ZONA.search(cabeza)):
            vistos.add(h)
            continue
        if not puede_ia():
            break
        enlace, texto = enlace_real(en["enlace"]), en["texto"]
        if f["tipo"] == "rss_enlaces" or len(texto) < 400:
            try:                                            # el feed solo trae un resumen: se abre la nota
                nota = "\n".join(l for l in html_a_lineas(bajar(enlace, intentos=1, timeout=20)) if len(l) > 40)
                if len(nota) > len(texto):
                    texto = nota
            except Exception:
                pass
        if len(texto) < 120:
            vistos.add(h)
            continue
        texto = (en["titulo"] + "\n" + (f"Publicado el {en['fecha']}\n" if en["fecha"] else "") + texto)[:5000]
        medio = (en["medio"] or dominio(enlace) or f["nombre"]) if f["tipo"] == "rss_enlaces" else f["nombre"]
        s, u = consulta_texto(d, medio, texto, f.get("ciudad", ""))
        r = ia(s, u, 1800)
        if r is None:
            if rendirse(h):
                vistos.add(h)
            continue
        leidos += 1
        vistos.add(h)
        eventos += validar(r, texto, medio, enlace, f.get("ciudad", ""))
    return eventos, leidos


# ---------------------------------------------------------------- lista de eventos
def fusionar(todos, hallados):
    """Agrega los nuevos; si ya existía, completa lo que faltaba (o lo actualiza si viene de la misma fuente)."""
    nuevos = 0
    for e in hallados:
        viejo = next((x for x in todos if mismo(x, e)), None)
        if viejo is None:
            e["creado"] = ahora_ms()
            todos.append(e)
            nuevos += 1
            continue
        misma_fuente = viejo.get("fuente") == e.get("fuente")
        for k in ("hora", "lugar", "direccion", "costo", "resumen", "fecha_fin", "evidencia"):
            if e.get(k) and (not viejo.get(k) or (misma_fuente and k != "evidencia")):
                viejo[k] = e[k]
        if not viejo.get("url"):
            viejo["url"] = e.get("url", "")
        if not viejo.get("ciudad"):
            viejo["ciudad"] = e.get("ciudad", "")
        viejo["actualizado"] = ahora_ms()
    return nuevos


def depurar(todos):
    """Repasa la lista guardada con las reglas actuales: horas parejas, fuera genéricos y fuera repetidos."""
    limpios = []
    for e in todos:
        e["hora"] = arreglar_hora(e.get("hora", ""))[:40]
        if es_generico(e):
            continue
        viejo = next((x for x in limpios if mismo(x, e)), None)
        if viejo is None:
            limpios.append(e)
            continue
        for k in ("hora", "lugar", "direccion", "costo", "resumen", "fecha_fin"):
            if e.get(k) and not viejo.get(k):
                viejo[k] = e[k]
    return limpios


def quitar_pasados(todos):
    d = hoy().isoformat()
    return [e for e in todos if (e.get("fecha_fin") or e.get("fecha") or "") >= d]


def main():
    os.makedirs(DATA, exist_ok=True)
    ruta_ev = os.path.join(DATA, "eventos.json")
    ruta_vistos = os.path.join(DATA, "vistos.json")
    ruta_estado = os.path.join(DATA, "estado.json")
    todos = leer(ruta_ev, {}).get("eventos", [])
    guardado = leer(ruta_vistos, {})
    orden_vistos = guardado.get("vistos", [])
    vistos = set(orden_vistos)
    fallidos.update(guardado.get("fallidos", {}))
    previo = {x["id"]: x for x in leer(ruta_estado, {}).get("fuentes", [])}
    antes = len(todos)
    todos = depurar(quitar_pasados(todos))
    log(f"Eventos guardados: {antes} (vigentes: {len(todos)}) | IA: {'sí' if LLAVE else 'NO (sin llave)'} | {MODELO}")

    fuentes_estado, nuevos_total = [], 0
    for f in FUENTES:
        if SOLO and f["id"] not in SOLO:
            continue
        est = dict(previo.get(f["id"], {}), id=f["id"], nombre=f["nombre"], url=f["url"], ciudad=f.get("ciudad", ""),
                   activa=True)
        antes_v = set(vistos)
        try:
            if not LLAVE:
                raise Exception("Falta la llave de DeepSeek")
            hallados, leidos = procesar_fuente(f, vistos)
            n = fusionar(todos, hallados)
            nuevos_total += n
            est.update(ok=ahora_ms(), error="", fallos=0, hallados=n, leidos=leidos)
            log(f"  {f['nombre'][:38]:38s} textos leídos: {leidos:3d}  eventos: {len(hallados):3d}  nuevos: {n:3d}")
        except Exception as ex:  # noqa
            est.update(error=str(ex)[:120], fallos=int(est.get("fallos", 0)) + 1)
            log(f"  {f['nombre'][:38]:38s} FALLÓ: {str(ex)[:90]}")
        for h in vistos - antes_v:
            orden_vistos.append(h)
        fuentes_estado.append(est)
        # se guarda tras cada fuente para no perder (ni volver a pagar) lo ya leído si algo se corta
        guardar(ruta_vistos, {"vistos": orden_vistos[-60000:],
                              "fallidos": {k: v for k, v in fallidos.items() if v < 3}})
        guardar_eventos(ruta_ev, todos)

    guardar_eventos(ruta_ev, todos)
    guardar(ruta_estado, {
        "revisado": ahora_ms(), "revisado_txt": dt.datetime.now(ZONA).strftime("%Y-%m-%d %H:%M"),
        "eventos": len(todos), "nuevos": nuevos_total, "con_ia": bool(LLAVE),
        "fuentes": fuentes_estado, "errores": errores[-10:],
        "consumo": {"consultas": usos_ia, "tokens_entrada": consumo["entrada"], "tokens_salida": consumo["salida"]},
    })
    log(f"Listo. Eventos vigentes: {len(todos)} | nuevos: {nuevos_total} | consultas a la IA: {usos_ia} | "
        f"tokens: {consumo} | minutos: {round((time.time() - INICIO) / 60, 1)}")
    for er in errores[-10:]:
        log("  aviso:", er)
    if fuentes_estado and all(x.get("error") for x in fuentes_estado) and LLAVE:
        sys.exit(1)


def guardar_eventos(ruta, todos):
    orden = sorted(todos, key=lambda e: (e.get("fecha") or "9999", e.get("hora") or "", e.get("titulo") or ""))
    limpios = [{k: v for k, v in e.items() if k != "actualizado"} for e in orden]
    anterior = leer(ruta, {})
    if anterior.get("eventos") == limpios:
        return False
    return guardar(ruta, {"version": 1, "generado": ahora_ms(), "eventos": limpios})


if __name__ == "__main__":
    main()
