#!/usr/bin/env python3
"""Genera el boletín diario: lee RSS, filtra y resume con IA, escribe docs/index.html."""
import concurrent.futures
import difflib
import html
import json
import os
import re
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import feedparser
import yaml

RAIZ = Path(__file__).parent
DOCS = RAIZ / "docs"
ARCHIVO = DOCS / "archivo"
VISTAS = DOCS / "vistas.json"
TZ = ZoneInfo("America/Santiago")
UA = "Mozilla/5.0 (compatible; MiBoletin/2.0)"
DIAS_ARCHIVO = 14

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]

SISTEMA = (
    "Eres el editor de un boletín matinal personal, en español de Chile. "
    "Trabajas solo con el texto que se te entrega. Reglas obligatorias:\n"
    "1) No inventes datos, cifras, nombres ni contexto que no estén en el texto.\n"
    "2) Cada nota que incluyas debe entenderse sola: quien lea debe saber de qué trata sin abrir "
    "el enlace. Si el titular es ambiguo, es el nombre de una columna o sección (una palabra suelta, "
    "un nombre propio sin contexto) y el texto no permite explicar de qué trata, DESCÁRTALA.\n"
    "3) El resumen dice qué ocurrió, quién y dónde, en 1 o 2 frases (máximo 260 caracteres), usando "
    "solo el texto entregado. Si solo hay titular y ese titular ya es una oración informativa completa, "
    "puedes dejar el resumen vacío. Nunca rellenes con generalidades.\n"
    "4) Si la nota está en otro idioma, traduce al español el título y el resumen.\n"
    "5) Descarta toda nota que no cumpla el criterio de la sección o que caiga en lo que se debe excluir, "
    "aunque aparezca en la lista. Es mejor devolver pocas notas, o ninguna, que rellenar.\n"
    "6) Si varias fuentes cubren el mismo hecho, elige solo la mejor nota.\n"
    "7) Las columnas de opinión se descartan, salvo que el texto permita explicar la tesis del autor; en "
    "ese caso incluye como máximo una por sección, con tipo \"opinion\" y un resumen que empiece con "
    "\"El autor sostiene que\".\n"
    "8) Tono neutro y sobrio, sin adjetivos valorativos. Atribuye las afirmaciones controvertidas a quien "
    "las hace.\n"
    "9) Responde únicamente con JSON válido, sin texto adicional."
)

INSTRUCCION_CONGRESO = (
    "Esta sección informa SOLO normas. Incluye una nota únicamente si identifica una norma o proyecto "
    "concreto (por su nombre o tema específico, y el número de boletín o de ley si aparece) y su etapa. "
    "En el campo \"etapa\" escribe exactamente una de estas: En discusión, Aprobado, Despachado, "
    "Publicado, Promulgado. El resumen debe decir qué establece o modifica la norma. Descarta cualquier "
    "nota que no nombre una norma concreta."
)


# ---------- lectura de fuentes ----------

def limpiar(texto):
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    texto = html.unescape(texto)
    return re.sub(r"\s+", " ", texto).strip()


def url_google(f):
    consulta = f["busqueda"] if f.get("busqueda") else f"site:{f['dominio']}"
    return ("https://news.google.com/rss/search?q="
            + quote_plus(consulta + " when:2d", safe=":")
            + "&hl=es-419&gl=CL&ceid=CL:es-419")


def leer(url):
    d = feedparser.parse(url, agent=UA)
    if not d.entries:
        detalle = getattr(d, "bozo_exception", "sin entradas")
        raise RuntimeError(f"sin entradas ({detalle})")
    return d.entries


def fecha_de(e):
    for clave in ("published_parsed", "updated_parsed"):
        if e.get(clave):
            return datetime(*e[clave][:6], tzinfo=timezone.utc)
    return None


def parecido(a, b):
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.8


def cargar_vistas(hoy, dias):
    """Notas mostradas en días anteriores (no se repiten)."""
    try:
        datos = json.loads(VISTAS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    limite = (datetime.strptime(hoy, "%Y-%m-%d") - timedelta(days=dias)).strftime("%Y-%m-%d")
    return [v for v in datos if limite <= v["fecha"] < hoy]


def ya_vista(nota, vistas):
    return any(nota["url"] == v["url"] or parecido(nota["titulo"], v["titulo"]) for v in vistas)


def recolectar(seccion, aj, ahora, vistas, errores):
    horas = seccion.get("horas", aj["horas"])
    limite = ahora - timedelta(hours=horas)
    por_fuente = []
    for f in seccion["fuentes"]:
        intentos = []
        if f.get("url"):
            intentos.append(f["url"])
        if f.get("dominio") or f.get("busqueda"):
            intentos.append(url_google(f))
        entradas, usada, ultimo_error = None, None, None
        for u in intentos:
            try:
                entradas, usada = leer(u), u
                break
            except Exception as ex:  # noqa: BLE001
                ultimo_error = ex
        if entradas is None:
            errores.append(f"{f['nombre']} ({seccion['nombre']}): {ultimo_error}")
            continue

        es_google = "news.google.com" in usada
        notas = []
        for e in entradas:
            titulo = limpiar(e.get("title"))
            enlace = e.get("link")
            if not titulo or not enlace:
                continue
            fecha = fecha_de(e)
            if fecha and fecha < limite:
                continue
            fuente = f["nombre"]
            extracto = ""
            if es_google:
                real = limpiar((e.get("source") or {}).get("title", ""))
                if real and titulo.endswith(" - " + real):
                    titulo = titulo[: -len(real) - 3]
                else:
                    titulo = re.sub(r"\s+-\s+[^-]+$", "", titulo)
                if f.get("busqueda") and real:
                    fuente = real
            else:
                extracto = limpiar(e.get("summary") or e.get("description"))[:600]
            nota = {"titulo": titulo, "url": enlace, "fuente": fuente, "fecha": fecha,
                    "extracto": extracto, "gn": es_google}
            if ya_vista(nota, vistas):
                continue
            notas.append(nota)
        notas.sort(key=lambda n: n["fecha"] or datetime.min.replace(tzinfo=timezone.utc),
                   reverse=True)
        por_fuente.append(notas[: aj["max_por_fuente"]])

    candidatas, i = [], 0
    while len(candidatas) < aj["max_candidatas"] and any(i < len(l) for l in por_fuente):
        for lista in por_fuente:
            if i < len(lista):
                candidatas.append(lista[i])
        i += 1
    candidatas = candidatas[: aj["max_candidatas"]]

    unicas = []
    for n in candidatas:
        if any(n["url"] == u["url"] or parecido(n["titulo"], u["titulo"]) for u in unicas):
            continue
        unicas.append(n)
    return unicas


def texto_pagina(url):
    """Descripción y primeros párrafos de una nota, para poder resumirla."""
    import requests
    r = requests.get(url, headers={"User-Agent": UA}, timeout=8)
    if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
        return ""
    h = r.text[:400000]
    desc = ""
    for tag in re.findall(r"<meta\b[^>]*>", h, re.I):
        clave = re.search(r'(?:property|name)=["\']([^"\']+)', tag, re.I)
        valor = re.search(r'content=["\']([^"\']*)', tag, re.I)
        if clave and valor and clave.group(1).lower() in ("og:description", "description"):
            desc = limpiar(valor.group(1))
            break
    parrafos = [limpiar(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", h, re.S | re.I)]
    cuerpo = " ".join(p for p in parrafos if len(p) > 70)[:900]
    return (desc + " " + cuerpo).strip()[:1100]


def enriquecer(candidatas):
    """Completa el extracto de las notas con RSS directo que traen poco texto."""
    pendientes = [c for c in candidatas if not c["gn"] and len(c["extracto"]) < 150][:16]

    def trabajo(c):
        try:
            return c, texto_pagina(c["url"])
        except Exception:  # noqa: BLE001
            return c, ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for c, texto in ex.map(trabajo, pendientes):
            if len(texto) > len(c["extracto"]):
                c["extracto"] = texto


# ---------- IA (Anthropic o Gemini) ----------

class IA:
    def __init__(self, aj):
        self.proveedor, self.cliente, self.modelos = None, None, []
        self.modelo_ok, self.buscados = None, False
        if os.environ.get("ANTHROPIC_API_KEY"):
            import anthropic
            self.cliente = anthropic.Anthropic()
            self.proveedor = "Anthropic"
            self.modelos = list(aj.get("modelos_anthropic", ["claude-haiku-5-5"]))
        elif os.environ.get("GEMINI_API_KEY"):
            from google import genai
            self.cliente = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
            self.proveedor = "Gemini"
            self.modelos = list(aj.get("modelos_gemini", ["gemini-3.8-flash", "gemini-flash-latest"]))

    def _una(self, modelo, prompt):
        if self.proveedor == "Anthropic":
            r = self.cliente.messages.create(
                model=modelo, max_tokens=3500, system=SISTEMA,
                messages=[{"role": "user", "content": prompt}])
            return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        r = self.cliente.models.generate_content(
            model=modelo, contents=prompt,
            config={"system_instruction": SISTEMA, "response_mime_type": "application/json",
                    "temperature": 0.2})
        return r.text

    def _buscar_modelos(self):
        """Si los modelos configurados ya no existen, busca un Gemini 'flash' vigente."""
        try:
            nombres = []
            for m in self.cliente.models.list():
                n = (getattr(m, "name", "") or "").replace("models/", "")
                if "flash" in n and not any(x in n for x in ("lite", "image", "tts", "live", "audio", "exp")):
                    nombres.append(n)
            return sorted(set(nombres), reverse=True)[:3]
        except Exception:  # noqa: BLE001
            return []

    def preguntar(self, prompt):
        ultimo = None
        for ronda in range(2):
            orden = ([self.modelo_ok] if self.modelo_ok else []) + \
                    [m for m in self.modelos if m != self.modelo_ok]
            for modelo in orden:
                for intento in range(3):
                    try:
                        texto = self._una(modelo, prompt)
                        self.modelo_ok = modelo
                        return texto
                    except Exception as ex:  # noqa: BLE001
                        ultimo = ex
                        s = str(ex)
                        if any(x in s for x in ("404", "NOT_FOUND", "no longer available")):
                            break  # el modelo no existe: pasar al siguiente
                        if any(x in s for x in ("401", "403", "API key", "PERMISSION", "UNAUTHENTICATED")):
                            raise RuntimeError(f"{self.proveedor}: clave rechazada ({ex})")
                        time.sleep(4 * (intento + 1))
            if ronda == 0 and self.proveedor == "Gemini" and not self.buscados:
                self.buscados = True
                nuevos = [m for m in self._buscar_modelos() if m not in self.modelos]
                if not nuevos:
                    break
                self.modelos += nuevos
            else:
                break
        raise RuntimeError(f"{self.proveedor}: {ultimo}")


def seleccionar(ia, seccion, candidatas, n):
    lineas = []
    for i, c in enumerate(candidatas):
        extracto = c["extracto"] if c["extracto"] else "(solo titular)"
        lineas.append(f"[{i}] ({c['fuente']}) {c['titulo']} | {extracto}")
    congreso = seccion.get("modo") == "congreso"
    prompt = (
        f"Sección: {seccion['nombre']}\n"
        f"Incluir: {' '.join(seccion['criterio'].split())}\n"
        f"Excluir: {' '.join(seccion.get('excluir', 'nada en particular').split())}\n"
        + (INSTRUCCION_CONGRESO + "\n" if congreso else "")
        + f"\nElige hasta {n} notas, de mayor a menor importancia; devuelve menos (o ninguna) si no "
        "hay suficientes que cumplan todas las reglas.\n"
        'Formato exacto: {"seleccion":[{"id":0,"titulo":"...","resumen":"...",'
        '"tipo":"noticia","etapa":""}]}\n'
        "El campo etapa solo se usa en la sección de normas; en las demás déjalo vacío.\n\n"
        "Notas:\n" + "\n".join(lineas)
    )
    texto = ia.preguntar(prompt)
    coincidencia = re.search(r"\{.*\}", texto, re.S)
    if not coincidencia:
        raise RuntimeError("la IA no devolvió JSON")
    datos = json.loads(coincidencia.group(0))
    elegidas, vistos, opiniones = [], set(), 0
    for s in datos.get("seleccion", []):
        i = s.get("id")
        if not (isinstance(i, int) and 0 <= i < len(candidatas)) or i in vistos:
            continue
        vistos.add(i)
        nota = dict(candidatas[i])
        nota["titulo"] = limpiar(s.get("titulo")) or nota["titulo"]
        nota["resumen"] = limpiar(s.get("resumen", ""))
        etapa = limpiar(s.get("etapa", ""))
        if s.get("tipo") == "opinion":
            if congreso or opiniones >= 1 or not nota["resumen"]:
                continue
            opiniones += 1
            etapa = "Opinión"
        if congreso and not etapa:
            continue
        # defensa: título corto y sin explicación no informa nada
        if len(nota["titulo"].split()) < 4 and not nota["resumen"]:
            continue
        nota["etiqueta"] = etapa
        elegidas.append(nota)
    return elegidas[:n]


# ---------- página ----------

def etiqueta_hora(dt, ahora):
    if not dt:
        return ""
    local = dt.astimezone(TZ)
    dif = (ahora.astimezone(TZ).date() - local.date()).days
    hora = local.strftime("%H:%M")
    if dif == 0:
        return f"hoy {hora}"
    if dif == 1:
        return f"ayer {hora}"
    return f"{local.day} {MESES[local.month - 1][:3]} {hora}"


def esc(t):
    return html.escape(t, quote=True)


CSS = """
:root{--fondo:#E9EDF0;--tinta:#16212B;--apagado:#566472;--linea:#C5CED6;--acento:#2640C8;--visitado:#6B5B95;--alerta:#B3261E}
@media (prefers-color-scheme:dark){:root{--fondo:#10171D;--tinta:#E6EBEF;--apagado:#93A0AC;--linea:#27333D;--acento:#8EA2FF;--visitado:#B7A6E0;--alerta:#FF8A80}}
*{box-sizing:border-box}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
body{margin:0;background:var(--fondo);color:var(--tinta);font:16px/1.5 "Public Sans",system-ui,-apple-system,"Segoe UI",sans-serif}
main,header.cab,footer{max-width:640px;margin:0 auto;padding-left:20px;padding-right:20px}
header.cab{padding-top:36px;padding-bottom:18px}
h1{font:600 clamp(32px,9vw,46px)/1.05 "Newsreader",Georgia,"Times New Roman",serif;letter-spacing:-.01em;margin:0 0 10px}
.sub{margin:0;color:var(--apagado);font-size:14px}
.aviso{margin:16px 0 0;padding:10px 14px;border-left:4px solid var(--alerta);font-size:14px}
nav{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--fondo) 92%,transparent);backdrop-filter:blur(8px);border-bottom:1px solid var(--linea)}
nav .fila{max-width:640px;margin:0 auto;padding:10px 20px;display:flex;gap:8px;overflow-x:auto;scrollbar-width:none}
nav .fila::-webkit-scrollbar{display:none}
nav a{flex:none;display:flex;align-items:center;gap:7px;padding:6px 12px;border:1px solid var(--linea);border-radius:999px;color:var(--tinta);text-decoration:none;font-size:14px;white-space:nowrap}
.punto{width:9px;height:9px;border-radius:50%;display:inline-block;flex:none}
section{padding-top:34px;scroll-margin-top:56px}
h2{display:flex;align-items:center;gap:10px;margin:0 0 6px;font:600 25px/1.2 "Newsreader",Georgia,serif}
h2 .cuenta{margin-left:auto;font:400 14px "Public Sans",system-ui,sans-serif;color:var(--apagado)}
.nota{padding:18px 0;border-top:1px solid var(--linea)}
.nota h3{margin:0 0 6px;font:500 20px/1.28 "Newsreader",Georgia,serif}
.nota h3 a{color:var(--tinta);text-decoration:none}
.nota h3 a:visited{color:var(--visitado)}
.nota h3 a:hover{text-decoration:underline;text-decoration-color:var(--acento)}
a:focus-visible{outline:3px solid var(--acento);outline-offset:3px;border-radius:4px}
.etiqueta{display:inline-block;margin:0 0 6px;padding:1px 9px;border:1px solid var(--linea);border-radius:999px;font-size:13px;font-weight:600}
.res{margin:0 0 8px;color:var(--tinta);opacity:.86;font-size:15px}
.meta{margin:0;display:flex;gap:14px;font-size:13px;color:var(--apagado)}
.meta .fuente{font-weight:600;color:var(--tinta);opacity:.8}
.vacio{padding:18px 0;border-top:1px solid var(--linea);color:var(--apagado);font-size:15px;margin:0}
.fallo{padding:18px 0;border-top:1px solid var(--linea);color:var(--alerta);font-size:15px;margin:0}
footer{padding-top:48px;padding-bottom:64px}
.fin{font:600 30px/1.15 "Newsreader",Georgia,serif;margin:0 0 6px}
.fin-sub{margin:0 0 28px;color:var(--apagado);font-size:14px}
footer h4{margin:22px 0 8px;font-size:14px;font-weight:600}
footer ul{list-style:none;padding:0;margin:0;display:flex;flex-wrap:wrap;gap:6px 14px;font-size:14px}
footer a{color:var(--acento)}
details{margin-top:22px;font-size:13px;color:var(--apagado)}
details summary{cursor:pointer}
details li{display:block;margin-top:4px}
"""

PAGINA = """<!doctype html>
<html lang="es-CL">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#E9EDF0" media="(prefers-color-scheme:light)">
<meta name="theme-color" content="#10171D" media="(prefers-color-scheme:dark)">
<title>Boletín del {{TITULO}}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,500;6..72,600&family=Public+Sans:wght@400;600&display=swap" rel="stylesheet">
<style>{{CSS}}</style>
</head>
<body>
<header class="cab">
<h1>{{FECHA}}</h1>
<p class="sub">{{SUBTITULO}}</p>
{{AVISO}}
</header>
<nav><div class="fila">{{NAV}}</div></nav>
<main>
{{SECCIONES}}
</main>
<footer>
<p class="fin">Eso es todo por hoy.</p>
<p class="fin-sub">La próxima edición sale mañana temprano.</p>
{{ARCHIVO}}
{{ERRORES}}
</footer>
</body>
</html>
"""


def mensaje_vacio(s, ahora):
    if s.get("modo") == "congreso":
        if ahora.astimezone(TZ).weekday() >= 5:
            return "Fin de semana: el Congreso no sesiona. No hay normas que informar."
        return ("Sin normas discutidas, aprobadas, publicadas ni promulgadas en las "
                "fuentes consultadas.")
    return "Sin notas relevantes que cumplan los criterios de esta sección."


def render(secciones, ahora, errores, fechas, en_archivo):
    local = ahora.astimezone(TZ)
    total = sum(len(s["notas"]) for s in secciones)
    nav, cuerpo = [], []
    for s in secciones:
        punto = f'<span class="punto" style="background:{esc(s["color"])}"></span>'
        nav.append(f'<a href="#{esc(s["id"])}">{punto}{esc(s["nombre"])}</a>')
        partes = [f'<section id="{esc(s["id"])}"><h2>{punto}{esc(s["nombre"])}'
                  f'<span class="cuenta">{len(s["notas"])}</span></h2>']
        if s.get("falla"):
            partes.append('<p class="fallo">Hoy no se pudo preparar esta sección: falló el '
                          'resumen automático. Se prefiere no mostrar notas sin revisar.</p>')
        elif not s["notas"]:
            partes.append(f'<p class="vacio">{esc(mensaje_vacio(s, ahora))}</p>')
        for n in s["notas"]:
            partes.append('<article class="nota">')
            if n.get("etiqueta"):
                partes.append(f'<span class="etiqueta">{esc(n["etiqueta"])}</span>')
            partes.append(f'<h3><a href="{esc(n["url"])}" rel="noopener">{esc(n["titulo"])}</a></h3>')
            if n.get("resumen"):
                partes.append(f'<p class="res">{esc(n["resumen"])}</p>')
            partes.append('<p class="meta">'
                          f'<span class="fuente">{esc(n["fuente"])}</span>'
                          f'<span>{esc(etiqueta_hora(n["fecha"], ahora))}</span></p></article>')
        partes.append("</section>")
        cuerpo.append("".join(partes))

    fallidas = [s["nombre"] for s in secciones if s.get("falla")]
    aviso = (f'<p class="aviso">Problema con la IA hoy en: {esc(", ".join(fallidas))}. '
             "Esas secciones no se muestran.</p>") if fallidas else ""

    base = "" if en_archivo else "archivo/"
    inicio = f'<li><a href="{"../" if en_archivo else ""}index.html">Edición de hoy</a></li>'
    enlaces = "".join(
        f'<li><a href="{base}{f}.html">{int(f[8:])} {MESES[int(f[5:7]) - 1][:3]}</a></li>'
        for f in fechas)
    archivo = f"<h4>Ediciones anteriores</h4><ul>{inicio}{enlaces}</ul>"

    if errores:
        items = "".join(f"<li>{esc(e)}</li>" for e in errores)
        err = f"<details><summary>{len(errores)} aviso(s) técnico(s)</summary><ul>{items}</ul></details>"
    else:
        err = ""

    fecha_txt = f"{DIAS[local.weekday()]} {local.day} de {MESES[local.month - 1]}"
    return (PAGINA
            .replace("{{CSS}}", CSS)
            .replace("{{TITULO}}", f"{local.day} de {MESES[local.month - 1]}")
            .replace("{{FECHA}}", esc(fecha_txt))
            .replace("{{SUBTITULO}}",
                     f"Actualizado a las {local.strftime('%H:%M')}. "
                     f"{total} notas en {len(secciones)} secciones.")
            .replace("{{AVISO}}", aviso)
            .replace("{{NAV}}", "".join(nav))
            .replace("{{SECCIONES}}", "\n".join(cuerpo))
            .replace("{{ARCHIVO}}", archivo)
            .replace("{{ERRORES}}", err))


# ---------- ejecución ----------

def main():
    socket.setdefaulttimeout(20)
    cfg = yaml.safe_load((RAIZ / "fuentes.yaml").read_text(encoding="utf-8"))
    aj = cfg["ajustes"]
    ahora = datetime.now(timezone.utc)
    hoy = ahora.astimezone(TZ).strftime("%Y-%m-%d")
    errores = []

    ia = IA(aj)
    if not ia.proveedor:
        print("ERROR: no hay clave de IA (ANTHROPIC_API_KEY o GEMINI_API_KEY en Secrets). "
              "No se publica una página sin filtrar.", file=sys.stderr)
        sys.exit(1)
    print(f"IA: {ia.proveedor}")

    vistas = cargar_vistas(hoy, aj.get("dias_sin_repetir", 4))
    secciones = []
    for s in cfg["secciones"]:
        n = s.get("notas", aj["notas_por_seccion"])
        sec = {"id": s["id"], "nombre": s["nombre"], "color": s["color"],
               "modo": s.get("modo", ""), "notas": [], "falla": False}
        candidatas = recolectar(s, aj, ahora, vistas, errores)
        print(f"{s['nombre']}: {len(candidatas)} candidatas")
        if candidatas:
            try:
                enriquecer(candidatas)
                sec["notas"] = seleccionar(ia, s, candidatas, n)
            except Exception as ex:  # noqa: BLE001
                sec["falla"] = True
                errores.append(f"IA en «{s['nombre']}»: {ex}")
                print(f"FALLA IA en {s['nombre']}: {ex}", file=sys.stderr)
        secciones.append(sec)

    if all(s["falla"] for s in secciones):
        print("ERROR: la IA falló en todas las secciones. No se actualiza la página.", file=sys.stderr)
        sys.exit(1)

    # memoria: lo mostrado hoy no se repite mañana
    previas = [v for v in (json.loads(VISTAS.read_text(encoding="utf-8")) if VISTAS.exists() else [])
               if v["fecha"] != hoy]
    nuevas = [{"url": n["url"], "titulo": n["titulo"], "fecha": hoy}
              for s in secciones for n in s["notas"]]
    limite = (datetime.strptime(hoy, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    VISTAS.parent.mkdir(parents=True, exist_ok=True)
    VISTAS.write_text(json.dumps([v for v in previas if v["fecha"] >= limite] + nuevas,
                                 ensure_ascii=False), encoding="utf-8")

    ARCHIVO.mkdir(parents=True, exist_ok=True)
    existentes = {p.stem for p in ARCHIVO.glob("*.html")} | {hoy}
    fechas = sorted(existentes, reverse=True)[:DIAS_ARCHIVO]
    for p in ARCHIVO.glob("*.html"):
        if p.stem not in fechas:
            p.unlink()

    (DOCS / "index.html").write_text(render(secciones, ahora, errores, fechas, False), encoding="utf-8")
    (ARCHIVO / f"{hoy}.html").write_text(render(secciones, ahora, errores, fechas, True), encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")

    total = sum(len(s["notas"]) for s in secciones)
    print(f"Listo: {total} notas publicadas; {len(errores)} aviso(s).")
    for e in errores:
        print(" -", e)


if __name__ == "__main__":
    main()
