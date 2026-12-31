# -*- coding: utf-8 -*-
"""Los SEIS carruseles de la mañana en Instagram, uno por categoría y por hora (pedido del editor, 31/12/2026).

Desde el lunes 4/1/2027 reemplazan en Instagram a los ~15 carruseles nota por nota. Facebook, la web y X siguen igual.

  - Campo: SIEMPRE la nota de la página 6, sola, como carrusel explicativo y en colaboración con @diarioyradioagro.
  - Locales A y Locales B: las notas de las páginas 2, 3, 4, 5 y 7, hasta 4 por carrusel. B lleva primero las
    policiales y se completa por familias de subcategorías (utils/subcategorias).
  - Radio: toda nota que diga «Radio del Centro» o «La Mañana del Centro», hasta 4; las que sobran van a su tema.
  - Deportes A (fútbol y básquet) y Deportes B (el resto): páginas 8, 9 y 10.

La PÁGINA no figura en el Drive, pero las notas vienen numeradas en orden de página y la p6 es la última antes de
deportes (en las 30 ediciones revisadas, 29 veces era de campo y la otra, la Fiesta del Resero): `corte()`.

ROTACIÓN: cada semana cada categoría avanza una hora y la de las 12 pasa a las 7 (`horarios`).

CÓMO CORRE: cron-job.org llama `--notes-carousel` a las 23:00 (domingo a jueves), a las 6:00 y después a los :50 y :02
de cada hora hasta las 12. La de las 23 arma el plan del día SIGUIENTE (state/carruseles_manana.json) y manda el mail
con los seis (pedido del editor, 31/12/2026: «las va a tener cargadas en Drive»). La de las 6 mira si algo cambió en el
Drive: si cambió, rehace todo y manda otro mail; si a las 23 no estaba la edición, lo hace ella. Las otras publican el
bloque de la hora justa; la de los :02 es el respaldo: si el bloque ya salió, no hace nada. Cada posteo se mide a las
48 horas. El botón «Frenar» del mail anota el bloque en state/carruseles_freno.json, que se lee antes de publicar.

CARRUSEL_CATEGORIAS=0 vuelve al carrusel nota por nota. CARRUSEL_CATEGORIAS_DESDE cambia el primer día."""
import base64
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import time
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from urllib.parse import urlencode

from utils import subcategorias as SC
from utils.config import get
from utils.logger import get_logger

logger = get_logger("carruseles_categoria")

TZ_AR = timezone(timedelta(hours=-3))
HORAS = (7, 8, 9, 10, 11, 12)
BLOQUES = ("campo", "locales_a", "locales_b", "radio", "deportes_a", "deportes_b")
NOMBRES = {"campo": "Campo", "locales_a": "Locales, política y cultura A", "locales_b": "Policiales y locales B",
           "radio": "Notas de radio", "deportes_a": "Fútbol y básquet", "deportes_b": "Más deportes"}
TOPE = 4                       # portada + 2 placas por nota: con 4 son 9 (Instagram admite 10 por carrusel)
DESDE = "2027-01-04"
ESTADO = Path(__file__).parent / "state" / "carruseles_manana.json"
FRENO = "state/carruseles_freno.json"
ESPERA_MAX_MIN = 15            # una corrida espera la hora justa si falta esto o menos
TARDE_MIN = 45                 # más tarde que esto el bloque no sale: ensuciaría la comparación de horarios
MAX_INTENTOS = 3
# Nombres de siempre: nombrarlos no es inventar un dato.
COMUNES = {"chivilcoy", "policia", "comunal", "municipio", "municipalidad", "provincia", "radio", "centro"}
HASHTAGS = {"campo": ("#Campo", "#Agro"), "locales_a": ("#Noticias",), "locales_b": ("#Noticias",),
            "radio": ("#RadioDelCentro", "#Entrevistas"), "deportes_a": ("#Deportes",), "deportes_b": ("#Deportes",)}
HASHTAG_DEPORTE = {"futbol": "#Fútbol", "basquet": "#Básquet"}
RADIO = re.compile(r"radio\s+del\s+centro|ma[ñn]ana\s+del\s+centro", re.I)
RESUMEN_MAX = 240
# Palabras que cambian la gravedad de un hecho: si no están en la nota, no pueden estar en la placa ni en el texto.
GRAVES = re.compile(r"\b(robo|robos|robar\w*|robad\w*|robaron|asalt\w*|asesin\w*|homicid\w*|femicid\w*|mat[oa]\w*|muert\w*|"
                    r"fallec\w*|condenad\w*|culpable\w*|detenid\w*|arrest\w*|abus\w*|viol[oa]\w*|estaf\w*|narco\w*|renunci\w*|"
                    r"despid\w*|denunci\w*)\b")
DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre",
         "diciembre")


# ---------------------------------------------------------------- cuándo y a qué hora
def inicio() -> date:
    try:
        return date.fromisoformat((get("CARRUSEL_CATEGORIAS_DESDE") or DESDE).strip())
    except ValueError:
        return date.fromisoformat(DESDE)


def activo(hoy: date | None = None) -> bool:
    if (get("CARRUSEL_CATEGORIAS") or "1").strip().lower() in ("0", "no", "false", "off"):
        return False
    return (hoy or datetime.now(TZ_AR).date()) >= inicio()


def de_noche(ahora: datetime | None = None) -> bool:
    """La corrida de las 23: prepara lo de mañana y no publica nada."""
    return (ahora or datetime.now(TZ_AR)).hour >= 22


def semana(hoy: date) -> int:
    """1 para la primera semana, 2 para la siguiente… (siempre de lunes a domingo)."""
    lunes = inicio() - timedelta(days=inicio().weekday())
    return (hoy - lunes).days // 7 + 1


def horarios(sem: int) -> dict:
    """{bloque: hora} de esa semana: cada semana avanza una hora y la de las 12 pasa a las 7."""
    return {b: HORAS[(i + sem - 1) % 6] for i, b in enumerate(BLOQUES)}


def fecha_larga(d: date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]}"


# ---------------------------------------------------------------- el reparto (sin red: se prueba solo)
def corte(notas: list) -> int | None:
    """La posición de la nota de la PÁGINA 6. Las notas vienen en orden de página: primero las de información (p2 a p5
    y p7), después la p6 y al final las de deportes (p8 a p10). Se busca el lugar que mejor separa la información de
    los deportes y la p6 es la última de antes; una nota de campo justo ahí suma. `notas`: [{es_deporte, es_campo}]."""
    n = len(notas)
    if n < 3:
        return next((i for i, x in enumerate(notas) if x["es_campo"]), None)
    if not any(x["es_deporte"] for x in notas):
        campo = [i for i, x in enumerate(notas) if x["es_campo"]]
        return campo[-1] if campo else None

    def puntos(i):
        return (sum(x["es_deporte"] for x in notas[i:]) + sum(not x["es_deporte"] for x in notas[:i])
                + (1.5 if notas[i - 1]["es_campo"] else 0), i)
    return max(range(1, n + 1), key=puntos) - 1


def _repetidas(notas: list) -> set:
    """Las que son la misma noticia que otra anterior (titular casi igual): van una sola vez."""
    fuera = set()
    for i, a in enumerate(notas):
        for j in range(i):
            if j not in fuera and SequenceMatcher(None, SC.plano(a["titular"]), SC.plano(notas[j]["titular"])).ratio() >= 0.85:
                fuera.add(i)
                break
    return fuera


def repartir(notas: list) -> tuple:
    """({bloque: [índices]}, [índices que no entran]). `notas`: [{titular, es_radio, es_campo, es_deporte, sub,
    deporte}] en el orden de la edición."""
    r = {b: [] for b in BLOQUES}
    fuera = _repetidas(notas)
    k = corte(notas)
    if k is not None:
        r["campo"] = [k]
        fuera.discard(k)
    sigue = [i for i in range(len(notas)) if i != k and i not in fuera]
    # Deportes: después de la p6 y que TRATE de deportes. Las de la p7 y las de información mezcladas van a Locales.
    es_dep_pag = lambda i: notas[i]["es_deporte"] and (k is None or i > k)      # noqa: E731
    dep = lambda i: "deportes_a" if notas[i]["deporte"] in ("futbol", "basquet") else "deportes_b"      # noqa: E731
    r["radio"] = [i for i in sigue if notas[i]["es_radio"]]
    info = [i for i in sigue if not notas[i]["es_radio"] and not es_dep_pag(i)]
    for i in sigue:
        if not notas[i]["es_radio"] and es_dep_pag(i):
            r[dep(i)].append(i)
    # Radio con más de 4: las últimas vuelven a su tema (propuesta aceptada por el editor).
    while len(r["radio"]) > TOPE:
        de_info = [i for i in r["radio"] if not es_dep_pag(i)]
        de_dep = [i for i in r["radio"] if es_dep_pag(i) and len(r[dep(i)]) < TOPE]
        if de_info and len(info) < 2 * TOPE:
            i = de_info[-1]
            info.append(i)
        elif de_dep:
            i = de_dep[-1]
            r[dep(i)].append(i)
        else:
            break
        r["radio"].remove(i)
    # Sin otros deportes ese día: el horario no queda vacío, va aparte el deporte con menos notas.
    if not r["deportes_b"] and len(r["deportes_a"]) >= 3:
        a = sorted(r["deportes_a"])
        d = {x: [i for i in a if notas[i]["deporte"] == x] for x in ("futbol", "basquet")}
        r["deportes_b"] = min(d.values(), key=len) if all(d.values()) else a[len(a) // 2 + len(a) % 2:]
        r["deportes_a"] = [i for i in a if i not in r["deportes_b"]]
    r["locales_a"], r["locales_b"] = _en_dos(sorted(info), notas)
    sobran = []
    for b in BLOQUES:
        r[b].sort()
        if b == "locales_b":                                  # primero lo policial
            r[b].sort(key=lambda i: (not SC.es_policial(notas[i]["sub"]), i))
        sobran += r[b][TOPE:]
        r[b] = r[b][:TOPE]
    return r, sorted(sobran)


def _en_dos(info: list, notas: list) -> tuple:
    """(A, B): B lleva las policiales y se completa hasta quedar parejos con las familias de FAMILIAS_B en orden, para
    que las notas parecidas vayan juntas."""
    pol = [i for i in info if SC.es_policial(notas[i]["sub"])]
    resto = [i for i in info if i not in pol]
    orden = {f: n for n, f in enumerate(SC.FAMILIAS_B)}
    resto.sort(key=lambda i: (orden.get(SC.familia(notas[i]["sub"]), 9), i))
    b, a = pol[:TOPE], pol[TOPE:]
    cupo_b = max(len(b), min(TOPE, len(info) // 2))
    while resto and len(b) < cupo_b:
        b.append(resto.pop(0))
    a += resto
    while len(a) > TOPE and len(b) < TOPE:
        b.append(a.pop(0))
    while len(a) < 2 and len(b) > 2:                          # día casi todo policial: A no queda vacío
        a.append(b.pop())
    return a, b


# ---------------------------------------------------------------- los textos, controlados contra la nota
def problemas(texto: str, fuente: str) -> list:
    """Lo que dice `texto` y NO está en la nota: números, nombres propios y citas. Lista vacía = se puede publicar."""
    f = " ".join(SC.plano(fuente).split())
    suelto = re.sub(r"[^\w ]+", " ", f)
    suelto = " ".join(suelto.split())
    palabras, numeros, mal = set(suelto.split()), set(re.findall(r"\d+", f)), []
    for n in re.findall(r"\d+", texto):
        if n not in numeros:
            mal.append(f"número {n}")
    for m in re.finditer(r"(?<![.!?:«“\"¿¡\n] )(?<!^)(?<![«“\"¿¡])\b([A-ZÁÉÍÓÚÑ][\wáéíóúñü]{2,})", texto):
        if SC.plano(m.group(1)) not in palabras | COMUNES:
            mal.append(f"nombre {m.group(1)}")
    for g in {m.group(1) for m in GRAVES.finditer(SC.plano(texto))}:
        if not re.search(r"\b" + g[:5], f) and not (g.startswith("muert") and re.search(r"\bfatal|\bfallec", f)):
            mal.append(f"palabra «{g}»")
    for c in re.findall(r"[«“\"]([^»”\"]{12,})[»”\"]", texto):
        limpia = " ".join(re.sub(r"[^\w ]+", " ", SC.plano(c)).split())
        if limpia not in suelto:
            mal.append(f"cita «{c[:40]}»")
    return mal


def _textos(n: dict) -> None:
    """Le pone a la nota `placa` (titular corto, el mismo de Facebook) y `resumen` (2 o 3 oraciones)."""
    import carrusel_notas as CN
    fuente = "\n".join([n["volanta"], n["titular"]] + n["cuerpo"])
    placa = CN._titular_placa_comun(n["volanta"], n["titular"], n["cuerpo"], hoy=n.get("fecha", ""))
    mal = problemas(placa, fuente)
    if mal:
        logger.warning(f"el titular «{placa[:60]}» dice algo que no está en la nota ({', '.join(mal)}); va el original")
        placa = titulo_entero(sin_ciudad(n["titular"]))
    placa = sin_ciudad(placa)
    primer = n["cuerpo"][0] if n["cuerpo"] else n["titular"]
    resumen = CN._resumen_nota(n["volanta"], n["titular"], n["cuerpo"], primer, max_chars=RESUMEN_MAX)
    mal = problemas(resumen, fuente)
    cabeza = SC.plano(f"{n['volanta']} {n['titular']}")
    if re.search(r"\bhurt|\bsustra", cabeza) and "rob" not in cabeza and re.search(r"\brob[oa]", SC.plano(resumen)):
        mal.append("dice «robo» y la nota habla de un hurto")
    if mal or len(resumen) > 380:
        logger.warning(f"el resumen de «{placa[:50]}» no pasa el control ({', '.join(mal) or 'largo'}); va el texto de la nota")
        resumen = CN._resumen_caption(primer, RESUMEN_MAX, tope=340)
    n["placa"], n["resumen"] = placa, resumen


_REVISION = """Sos el verificador de datos de un diario. De cada nota tenés el TEXTO original y las PLACAS que se van a
publicar. Marcá fiel=false si las placas dicen algo que el texto no dice o lo cambian: datos mezclados (una causa, una
condición o una fecha que en el texto corresponde a otra cosa), una promesa dada por hecha, un cargo, un lugar o un
resultado distinto, o una acusación más grave que la del texto. Resumir u omitir está bien: no lo marques. En motivo,
qué está mal, en pocas palabras; en donde, si el error está en el título («titulo»), en el resto («resumen») o en «ambos».

"""


def _verificar(notas: list, pedir=None) -> list:
    """Las notas cuyos textos NO son fieles al original, según una segunda lectura de la IA: [(nota, motivo, dónde)]. Es la red
    para lo que `problemas` no ve (datos ciertos, pero mezclados). Nunca lanza."""
    if not notas:
        return []
    try:
        if pedir is None:
            from utils import gemini
            key = gemini._clave_por_defecto()
            esquema = {"type": "OBJECT", "required": ["notas"], "properties": {"notas": {"type": "ARRAY", "items": {
                "type": "OBJECT", "required": ["n", "fiel", "motivo", "donde"], "properties": {
                    "donde": {"type": "STRING", "enum": ["titulo", "resumen", "ambos"]},
                    "n": {"type": "INTEGER"}, "fiel": {"type": "BOOLEAN"}, "motivo": {"type": "STRING"}}}}}}

            def pedir(texto):
                return gemini._post_json([{"text": texto}], key, get("GEMINI_MODEL") or gemini._MODELO_DEFAULT, esquema,
                                         key_pool=gemini._gemini_keys(key), razonamiento="low")
        partes = []
        for i, n in enumerate(notas, 1):
            placas_ = [n["placa"], n["resumen"]] + [f"{l['titulo']}: {l['texto']}" for l in n.get("laminas") or []]
            partes.append(f"=== n={i}\nTEXTO: {n['volanta']}. {n['titular']}. {' '.join(n['cuerpo'])[:9000]}\nPLACAS: título: " + " | ".join(placas_))
        return [(notas[d["n"] - 1], d.get("motivo") or "", d.get("donde") or "ambos") for d in (pedir(_REVISION + "\n\n".join(partes)) or {}).get("notas") or []
                if d.get("fiel") is False and 1 <= int(d.get("n") or 0) <= len(notas)]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"la segunda revisión no se pudo hacer ({type(e).__name__}); queda el control de datos")
        return []


def titulo_entero(titular: str, tope: int = 110) -> str:
    """El titular de la redacción en hasta `tope` letras, cortado donde la frase cierra: antes de una coma, dos puntos,
    un punto o un «y», sin comillas abiertas y nunca con «…»."""
    t = " ".join((titular or "").split()).rstrip(".")
    if len(t) <= tope:
        return t
    mejor = ""
    for m in re.finditer(r"[,:;.](?=\s)|\s(?=[ye]\s\w+(?:ó|ron)\b)|\s(?=(?:mientras|tras)\s)", t):
        c = t[:m.start()].strip()
        if c.count("“") > c.count("”"):
            c = c + "”" if len(c) - c.rindex("“") > 25 else ""      # una cita se cierra solo si quedó una idea
        if 25 <= len(c) <= tope and c.count("«") == c.count("»") and c.count('"') % 2 == 0:
            mejor = c
    return mejor or t[:tope].rsplit(" ", 1)[0]


def _al_original(n: dict, que: str = "ambos") -> None:
    """Los textos de la nota, tal cual los escribió la redacción: el título, el resumen o los dos."""
    import carrusel_notas as CN
    if que in ("titulo", "ambos"):
        n["placa"] = titulo_entero(sin_ciudad(n["titular"]))
    if que == "titulo":
        return
    n["resumen"] = CN._resumen_caption(n["cuerpo"][0] if n["cuerpo"] else n["titular"], RESUMEN_MAX, tope=340)
    if n.get("laminas"):
        n["laminas"] = CN._laminas_de_parrafos(n["cuerpo"])


def sin_ciudad(titulo: str) -> str:
    """Sin el «Chivilcoy:» de adelante, que es para Google: en la placa ocupaba un renglón entero."""
    t = re.sub(r"^\s*chivilcoy\s*:\s*", "", titulo or "", flags=re.I)
    return t[:1].upper() + t[1:]


def etiqueta(n: dict, bloque: str) -> str:
    """Lo que va arriba del titular en la placa: el deporte o la subcategoría."""
    if bloque.startswith("deportes") or n["deporte"] in ("futbol", "basquet"):
        v = (n["volanta"] or "").strip()
        base = {"futbol": "Fútbol", "basquet": "Básquet"}.get(n["deporte"])
        return base or (v if 0 < len(v) <= 28 and not re.search(r"[\d$]", v) else "Deportes")
    return SC.nombre(n["sub"])


def titulo_portada(bloque: str, notas: list) -> str:
    if bloque.startswith("locales"):                          # los dos dicen solo «Locales» (el editor, 31/12/2026)
        return "LOCALES"
    if bloque == "radio":
        return "ENTREVISTAS DE RADIO DEL CENTRO"
    if bloque == "campo":
        return "CAMPO"
    d = {n["deporte"] for n in notas}
    if bloque == "deportes_a" or d <= {"futbol"} or d <= {"basquet"}:
        return "FÚTBOL" if d == {"futbol"} else "BÁSQUET" if d == {"basquet"} else "FÚTBOL Y BÁSQUET"
    return "MÁS DEPORTES"


def caption(bloque: str, notas: list, hoy: date, pregunta: str = "") -> str:
    """El texto del posteo. Arranca con 📰: así lo reconoce el informe semanal (metricas_redes/etiquetas)."""
    import carrusel_notas as CN
    if len(notas) == 1:
        lineas = [f"{notas[0]['placa'].rstrip('.')}.", notas[0]["resumen"]]
    else:
        lineas = [f"📌 {n['resumen']}" for n in notas]
    tags = ["#Chivilcoy", "#DiarioLaCampaña"] + list(HASHTAGS[bloque])
    for n in notas:
        t = "#" + "".join(p[:1].upper() + p[1:] for p in re.findall(r"\w+", SC.nombre(n["sub"]))
                          ) if n["deporte"] == "no" and bloque != "campo" else HASHTAG_DEPORTE.get(n["deporte"], "")
        if t and t not in tags:
            tags.append(t)
    cuantas = f"las {len(notas)} noticias" if len(notas) > 1 else "los detalles"
    partes = [f"📰 {titulo_portada(bloque, notas)} · {fecha_larga(hoy).capitalize()}", "\n\n".join(lineas),
              f"👉 Deslizá para conocer {cuantas}."]
    if pregunta:
        partes.append(f"💬 {pregunta}")
    partes += ["📤 Si conocés a alguien a quien le sirva, compartíselo.", f"📲 Más noticias en {CN._site()}",
               " ".join(tags[:8])]
    return "\n\n".join(partes)


# ---------------------------------------------------------------- las placas
def placas(bloque: str, notas: list, carpeta: Path) -> list:
    """Las placas en orden. Con una sola nota (Campo, siempre) es el carrusel explicativo de una nota; con más, la
    portada del bloque y dos por nota: titular con foto y resumen."""
    import shutil

    import carrusel_notas as CN
    import story_image as SI
    from story_image import compose_carrusel_slide, compose_lamina_carrusel, compose_tapa_slide, es_horizontal
    carpeta.mkdir(parents=True, exist_ok=True)
    if len(notas) == 1:
        n = notas[0]
        crudo = {"image": Path(n["image"]), "docx": Path(n["docx"]), "key": n["key"]}
        fijas = n.get("laminas")
        hechas = CN._carrusel_explicativo(crudo, titulo_portada(bloque, notas).capitalize(), n["placa"], n["cuerpo"],
                                          n["cuerpo"][0] if n["cuerpo"] else "", CN._site(),
                                          escribir=(lambda *_: fijas) if fijas else None,
                                          portada_sola=False)      # la portada dice siempre la categoría y el título
        return hechas
    total, sitio = 1 + 2 * len(notas), CN._site()
    # La foto de la portada: la primera que no sea un afiche y sea apaisada; si no hay, la de la primera nota.
    tapa = next((n for n in notas if es_horizontal(Path(n["image"])) and not CN._es_afiche(Path(n["image"]))), notas[0])
    # Locales A y B: las fotos de todas sus notas (el editor, 31/12/2026).
    fotos = [Path(n["image"]) for n in notas] if bloque.startswith("locales") else Path(tapa["image"])
    crudas = [SI.compose_portada_bloque(fotos, titulo_portada(bloque, notas), [n["placa"] for n in notas],
                                        sitio, idx=1, total=total)]
    salida = [_mover(crudas[0], carpeta / "01.jpg", shutil)]
    for k, n in enumerate(notas):
        foto, tema, i = Path(n["image"]), ("grafito", "claro")[k % 2], 2 + 2 * k
        if CN.portada_sin_placa(foto):
            p = compose_tapa_slide(foto)
        else:
            p = compose_carrusel_slide(foto, n["etiqueta"], n["placa"], "", site_url=sitio, idx=i, total=total,
                                       tema=tema, afiche=es_horizontal(foto) and CN._es_afiche(foto))
        salida.append(_mover(p, carpeta / f"{i:02d}.jpg", shutil))
        p = compose_lamina_carrusel(None, n["etiqueta"], n["placa"], n["resumen"], sitio, idx=i + 1, total=total, tema=tema)
        salida.append(_mover(p, carpeta / f"{i + 1:02d}.jpg", shutil))
    return salida


def _mover(origen, destino: Path, shutil) -> Path:
    shutil.move(str(origen), destino)
    return destino


# ---------------------------------------------------------------- el plan del día
def leer_estado() -> dict:
    try:
        d = json.loads(ESTADO.read_text(encoding="utf-8"))
        return {"dias": dict(d.get("dias") or {}), "sobras": dict(d.get("sobras") or {})}
    except (OSError, ValueError, AttributeError):
        return {"dias": {}, "sobras": {}}


def guardar_estado(st: dict) -> None:
    """Quedan los últimos 130 días (las 12 semanas de prueba y algo más); los textos, solo de los últimos 3."""
    dias = dict(sorted(st["dias"].items())[-130:])
    for f in list(dias)[:-3]:
        for b in dias[f]["bloques"].values():
            b.pop("caption", None)
            b["notas"] = [{k: n[k] for k in ("key", "placa", "etiqueta", "sub") if k in n} for n in b.get("notas") or []]
    ESTADO.parent.mkdir(exist_ok=True)
    ESTADO.write_text(json.dumps({"dias": dias, "sobras": st["sobras"]}, ensure_ascii=False, indent=1), encoding="utf-8")


def leer_notas(crudas: list, clasificar=None) -> list:
    """Las notas de la edición, leídas y clasificadas, en el orden del número del archivo."""
    import carrusel_notas as CN
    salida = []
    for c in sorted(crudas, key=CN._orden):
        volanta, titular, cuerpo = CN._parse_nota(c["docx"])
        titular = titular or c.get("titular") or c["title"]
        salida.append({"key": c["key"], "docx": str(c["docx"]), "image": str(c["image"]), "page": c.get("page") or 0,
                       "volanta": volanta, "titular": titular, "cuerpo": cuerpo})
    pares = [(f"{n['volanta']} — {n['titular']}" if n["volanta"] else n["titular"], "\n".join(n["cuerpo"])) for n in salida]
    for n, (t, c), s in zip(salida, pares, (clasificar or SC.clasificar)(pares)):
        n.update(sub=s["sub"], deporte=s["deporte"], es_radio=bool(RADIO.search(f"{t}\n{c}")),
                 es_campo=s["campo"], es_deporte=s["deporte"] != "no")
    return salida


def _de_ayer(st: dict, bloque: str, hoy: date, usadas: set, posts_folder: Path) -> list:
    """Las notas de ese bloque que quedaron afuera en la edición anterior (hasta 4 días, por el fin de semana)."""
    s = st["sobras"]
    try:
        dias = (hoy - date.fromisoformat(s.get("fecha") or "2000-01-01")).days
    except ValueError:
        return []
    if not 1 <= dias <= 4:
        return []
    salida = []
    for n in s.get("notas") or []:
        docx, img = posts_folder / n["rel_docx"], posts_folder / n["rel_image"]
        if n.get("bloque") == bloque and n["key"] not in usadas and docx.is_file() and img.is_file():
            salida.append(dict(n, docx=str(docx), image=str(img), de_ayer=True))
    return salida


def preparar(crudas: list, posts_folder: Path, hoy: date, st: dict, ledger: set, clasificar=None, textos=None,
             preguntar=None, verificar=None) -> dict:
    """El plan del día: qué notas van en cada bloque, con sus textos."""
    notas = [n for n in leer_notas(crudas, clasificar)]
    reparto, sobran = repartir(notas)
    sem, plan = semana(hoy), {}
    # Si el plan se rehace (cambió algo en el Drive), las sobras que valen son las de la edición anterior.
    previas = st["sobras"].get("previas") or {} if st["sobras"].get("fecha") == hoy.isoformat() else dict(st["sobras"], previas=None)
    st["sobras"] = previas
    hs = horarios(sem)
    usadas = set(ledger)
    if preguntar is None:
        from utils import pregunta_final as PF
        preguntar = PF.pregunta
    for b in sorted(BLOQUES, key=hs.get):
        elegidas = [notas[i] for i in reparto[b] if notas[i]["key"] not in ledger]
        if len(elegidas) < 2 and b not in ("campo",):
            elegidas += _de_ayer(st, b, hoy, usadas, posts_folder)[:2 - len(elegidas)]
        usadas |= {n["key"] for n in elegidas}
        for n in elegidas:
            n["etiqueta"], n["fecha"] = etiqueta(n, b), hoy.isoformat()
            (textos or _textos)(n)
        if len(elegidas) == 1:                                 # una sola: explicativo, con las láminas ya escritas
            _laminas(elegidas[0])
        for n, motivo, donde in (verificar or _verificar)(elegidas):
            logger.warning(f"segunda revisión: «{n['placa'][:60]}» no es fiel ({donde}: {motivo}); va el texto original")
            _al_original(n, donde)
        p = {"hora": hs[b], "estado": "pendiente" if elegidas else "sin notas", "notas": elegidas,
             "policiales": sum(SC.es_policial(n["sub"]) for n in elegidas)}
        if elegidas:
            # La pregunta para comentar es sobre la primera nota que la admita (en las policiales no va).
            pregunta = next((q for q in (preguntar(n["placa"], " ".join(n["cuerpo"])) for n in elegidas) if q), "")
            p["caption"] = caption(b, elegidas, hoy, pregunta)
        plan[b] = p
        logger.info(f"[{hs[b]}:00] {NOMBRES[b]}: " + (" | ".join(f"{n['etiqueta']}: {n['placa'][:45]}" for n in elegidas)
                                                     or "SIN NOTAS, ese horario no sale"))
    dep = lambda n: "deportes_a" if n["deporte"] in ("futbol", "basquet") else "deportes_b"      # noqa: E731
    st["sobras"] = {"fecha": hoy.isoformat(), "notas": [], "previas": previas}
    for i in sobran:
        n = notas[i]
        logger.info(f"no entra hoy en Instagram (sale en la web y en Facebook): «{n['titular'][:70]}»")
        try:
            rel = {"rel_docx": Path(n["docx"]).relative_to(posts_folder).as_posix(),
                   "rel_image": Path(n["image"]).relative_to(posts_folder).as_posix()}
        except ValueError:
            continue
        b = "radio" if n["es_radio"] else dep(n) if n["es_deporte"] else "locales_a"
        st["sobras"]["notas"].append(dict(n, bloque=b, **rel))
    return {"preparado": datetime.now(TZ_AR).isoformat(timespec="minutes"), "semana": sem, "n_notas": len(crudas),
            "bloques": plan}


def huella(crudas: list) -> str:
    """Lo que hay en el Drive para esa edición (nombres, textos y fotos): si cambia, el plan se rehace."""
    h = hashlib.sha1()
    for c in sorted(crudas, key=lambda c: c["key"]):
        h.update(c["key"].encode("utf-8"))
        for f in (Path(c["docx"]), Path(c["image"])):
            h.update(hashlib.sha1(f.read_bytes()).digest() if f.is_file() else b"-")
    return h.hexdigest()


def _laminas(n: dict) -> None:
    """Las láminas del carrusel de una sola nota, escritas una vez (el mail y el posteo llevan las mismas)."""
    import carrusel_notas as CN
    from utils import gemini
    fuente = "\n".join([n["volanta"], n["titular"]] + n["cuerpo"])
    laminas = gemini.laminas_explicativas(n["volanta"], n["titular"], "\n\n".join(n["cuerpo"])) or []
    for l in laminas:
        mal = problemas(l["texto"], fuente) + problemas(l["titulo"], fuente)
        if mal:
            logger.warning(f"las láminas de «{n['placa'][:50]}» no pasan el control ({', '.join(mal)}); van los párrafos")
            laminas = []
            break
    n["laminas"] = laminas or CN._laminas_de_parrafos(n["cuerpo"])


# ---------------------------------------------------------------- el freno (botón del mail)
def _github():
    tok, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not (tok and repo):
        return None
    return (f"https://api.github.com/repos/{repo}/contents/{FRENO}",
            {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})


def _leer_freno(http) -> tuple:
    """({"fecha", "bloques"}, sha). Se lee de GitHub y no del disco: el botón pudo tocarse con esta corrida andando."""
    url, h = _github()
    r = http.get(url, headers=h, params={"ref": "main"}, timeout=20)
    if r.status_code == 404:
        return {}, None
    r.raise_for_status()
    d = r.json()
    return json.loads(base64.b64decode(d.get("content") or "").decode("utf-8") or "{}"), d.get("sha")


def frenados(hoy: date, http=None) -> set:
    if http is None:
        if not _github():
            return set()
        import requests as http
    for intento in range(3):
        try:
            d, _sha = _leer_freno(http)
            return set(d.get("bloques") or []) if d.get("fecha") == hoy.isoformat() else set()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[freno] no pude leer qué está frenado ({type(e).__name__})")
            time.sleep(3 * intento)
    return set()


def frenar(valor: str, http=None) -> bool:
    """`--frenar-carrusel 2027-01-04:locales_a` (o `:todos`): lo llama el botón del mail."""
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):([a-z_]+)", (valor or "").strip())
    if not m or m.group(2) not in BLOQUES + ("todos",):
        logger.error(f"[freno] pedido inválido: {valor!r}")
        return False
    fecha, bloques = m.group(1), list(BLOQUES) if m.group(2) == "todos" else [m.group(2)]
    if not _github():
        logger.error("[freno] sin GITHUB_TOKEN no se puede frenar")
        return False
    if http is None:
        import requests as http
    url, h = _github()
    for _intento in range(5):
        d, sha = _leer_freno(http)
        ya = set(d.get("bloques") or []) if d.get("fecha") == fecha else set()
        cuerpo = {"message": "Carruseles: freno del editor [skip ci]", "branch": "main",
                  "content": base64.b64encode(json.dumps({"fecha": fecha, "bloques": sorted(ya | set(bloques))}, indent=1)
                                              .encode("utf-8")).decode("ascii")}
        if sha:
            cuerpo["sha"] = sha
        p = http.put(url, headers=h, json=cuerpo, timeout=30)
        if p.status_code in (200, 201):
            logger.info(f"[freno] frenado: {', '.join(bloques)} del {fecha}")
            return True
        if p.status_code not in (409, 422):
            logger.error(f"[freno] GitHub no lo tomó (HTTP {p.status_code})")
            return False
        time.sleep(2)
    return False


# ---------------------------------------------------------------- el mail de las 6
def _boton(texto: str, valor: str, color: str) -> str:
    base, tok = (get("APPROVE_WEBAPP_URL") or "").strip(), (get("WEBAPP_TOKEN") or "").strip()
    if not (base and tok):
        return ""
    u = f"{base}?{urlencode({'action': 'frenar', 'valor': valor, 'token': tok})}"
    return (f'<a href="{html.escape(u)}" style="display:inline-block;background:{color};color:#fff;text-decoration:none;'
            f'padding:10px 18px;border-radius:8px;font-weight:600">{texto}</a>')


def _hoja(rutas: list, destino: Path) -> Path:
    """Todas las placas de un carrusel en una sola imagen, para el mail."""
    from PIL import Image
    w, h, cols = 300, 375, 5
    filas = (len(rutas) + cols - 1) // cols
    hoja = Image.new("RGB", (cols * (w + 8) + 8, filas * (h + 8) + 8), (214, 214, 218))
    for i, r in enumerate(rutas):
        with Image.open(r) as im:
            hoja.paste(im.convert("RGB").resize((w, h)), (8 + (i % cols) * (w + 8), 8 + (i // cols) * (h + 8)))
    destino.parent.mkdir(parents=True, exist_ok=True)
    hoja.save(destino, quality=82)
    return destino


def armar_mail(dia: dict, hoy: date, hojas: dict, cuando: str = "hoy", cambio: bool = False) -> EmailMessage:
    msg = EmailMessage()
    f = hoy.isoformat()
    msg["Subject"] = (("CAMBIARON: carruseles" if cambio else "Carruseles") + f" de {cuando} en Instagram ({fecha_larga(hoy)}): "
                      "miralos antes de que salgan")
    aviso = "<p><b>La edición cambió en el Drive después del mail anterior: vale este.</b></p>" if cambio else ""
    partes, plano = [], []
    for b, p in sorted(dia["bloques"].items(), key=lambda x: x[1]["hora"]):
        cab = f"{p['hora']}:00 · {NOMBRES[b]}"
        if not p["notas"]:
            partes.append(f'<h2 style="color:#999">{cab}</h2><p>No hay notas de esta categoría: ese horario no sale.</p>')
            plano.append(f"{cab}: sin notas, no sale")
            continue
        lista = "".join(f"<li><b>{html.escape(n['etiqueta'])}:</b> {html.escape(n['placa'])}"
                        + (" <i>(de la edición anterior)</i>" if n.get("de_ayer") else "") + "</li>" for n in p["notas"])
        img = f'<img src="cid:{b}" style="width:100%;max-width:760px;border-radius:8px">' if b in hojas else (
            "<p><b>No se pudieron armar las placas de este bloque.</b></p>")
        partes.append(f'<h2 style="color:#e2620c;margin:34px 0 6px">{cab}</h2><ul>{lista}</ul>{img}'
                      f'<p>{_boton("Frenar este", f"{f}:{b}", "#444")}</p>')
        plano.append(f"{cab}\n" + "\n".join(f"  - {n['placa']}" for n in p["notas"]))
    msg.set_content(f"Carruseles de {cuando} en Instagram. Salen solos a su hora si no los frenás.\n\n" + "\n\n".join(plano))
    cuerpo = (f'<div style="font-family:system-ui,Arial;max-width:780px;margin:auto;color:#222;font-size:15px">'
              f'<h1 style="font-size:22px">Carruseles de {cuando}, {fecha_larga(hoy)}</h1>{aviso}'
              f'<p>Semana {dia["semana"]} de la prueba. <b>Salen solos a su hora si no los frenás.</b> El freno tarda '
              f'unos 3 minutos en hacer efecto. Si corregís una nota en el Drive antes de las 6, el carrusel se rehace con el '
              f'texto nuevo.</p>{_boton(f"Frenar todos los de {cuando}", f"{f}:todos", "#b00020")}'
              + "".join(partes) + "</div>")
    msg.add_alternative(cuerpo, subtype="html")
    parte = msg.get_payload()[1]
    for b, ruta in hojas.items():
        parte.add_related(Path(ruta).read_bytes(), "image", "jpeg", cid=f"<{b}>", filename=f"{b}.jpg")
    return msg


def _mandar(msg: EmailMessage) -> bool:
    remitente, clave = get("MAIL_FROM"), get("MAIL_APP_PASSWORD")
    destino = (get("VIDEOS_NOTIFY_EMAIL") or get("FARMACIAS_NOTIFY_EMAIL") or remitente or "").strip()
    if not (remitente and clave and destino):
        logger.warning("sin credenciales de mail: no se manda la vista previa")
        return False
    msg["From"], msg["To"] = formataddr((get("MAIL_FROM_NAME") or "Diario La Campaña", remitente)), destino
    for intento in range(3):
        try:
            with smtplib.SMTP(get("SMTP_HOST") or "smtp.gmail.com", int(get("SMTP_PORT") or 587), timeout=60) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(remitente, clave)
                s.send_message(msg)
            return True
        except Exception as e:  # noqa: BLE001 — sin mail los carruseles salen igual
            logger.error(f"no se pudo mandar la vista previa ({type(e).__name__})")
            time.sleep(5 * intento)
    return False


# ---------------------------------------------------------------- la medición a las 48 horas
METRICAS = ("reach", "views", "likes", "comments", "shares", "saved", "follows", "total_interactions")


def _insights(media_id: str) -> dict:
    import requests
    for mets in (METRICAS, METRICAS[:6]):
        r = requests.get(f"https://graph.facebook.com/v24.0/{media_id}/insights", timeout=30,
                         params={"metric": ",".join(mets), "access_token": get("INSTAGRAM_ACCESS_TOKEN")})
        if r.ok:
            return {x["name"]: (x.get("values") or [{}])[0].get("value") for x in r.json().get("data") or []}
    return {}


def medir(st: dict, ahora: datetime, insights=None) -> int:
    """Anota una sola vez los números de cada carrusel cuando cumple 48 horas (la planilla cuenta los medidos entre 47 y
    50; los que se midan más tarde quedan anotados con su edad real)."""
    hechas = 0
    for dia in st["dias"].values():
        for p in dia["bloques"].values():
            if p.get("estado") != "publicado" or not p.get("id") or p.get("metricas") or not p.get("salio"):
                continue
            edad = (ahora - datetime.fromisoformat(p["salio"])).total_seconds() / 3600
            if not 47.98 <= edad <= 24 * 10:
                continue
            try:
                m = (insights or _insights)(p["id"])
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[medición] {p['id']}: {type(e).__name__}")
                continue
            if m:
                p["metricas"] = dict(m, horas=round(edad, 1))
                hechas += 1
    return hechas


# ---------------------------------------------------------------- la corrida
def _carpeta(hoy: date, bloque: str) -> Path:
    return Path(__file__).parent / "historias_preview" / "categorias" / hoy.isoformat() / bloque


def _rutas_al_dia(p: dict, crudas: list, posts_folder: Path) -> None:
    """Las rutas del plan, puestas al día por si la carpeta de esta corrida es otra."""
    por_clave = {c["key"]: c for c in crudas}
    for n in p["notas"]:
        c = por_clave.get(n["key"])
        if c:
            n["docx"], n["image"] = str(c["docx"]), str(c["image"])
        elif n.get("rel_docx"):
            n["docx"], n["image"] = str(posts_folder / n["rel_docx"]), str(posts_folder / n["rel_image"])


def publicar_bloque(bloque: str, p: dict, hoy: date) -> str:
    from platforms import instagram
    rutas = placas(bloque, p["notas"], _carpeta(hoy, bloque))
    p["placas"] = len(rutas)
    previo = ya_esta(p)
    if previo:
        logger.info(f"[instagram] {NOMBRES[bloque]}: ya estaba publicado, no se repite")
        return previo
    r = instagram.publish_carousel(p["caption"], rutas, colab="p6" if bloque == "campo" else False)
    if r.get("colab"):
        p["colab"] = r["colab"]
    return str(r.get("id") or "")


def ya_esta(p: dict, pedir=None) -> str:
    """El id del carrusel si YA está en la cuenta (mismo arranque: categoría, fecha y primera
    noticia; los dos de Locales empiezan con la misma línea), o "". Cubre los dos casos que
    lo repetirían: Instagram dijo «falló» y lo publicó igual, o la corrida anterior no pudo guardar el registro."""
    def arranque(t):
        return " ".join((t or "").split("👉")[0].split())[:160]
    titulo = arranque(p.get("caption"))
    if not titulo:
        return ""
    try:
        if pedir is None:
            import requests

            def pedir():
                r = requests.get(f"https://graph.facebook.com/v24.0/{get('INSTAGRAM_USER_ID')}/media", timeout=30,
                                 params={"fields": "id,caption", "limit": 25, "access_token": get("INSTAGRAM_ACCESS_TOKEN")})
                r.raise_for_status()
                return r.json().get("data") or []
        return next((str(m["id"]) for m in pedir() if arranque(m.get("caption")) == titulo), "")
    except Exception as e:  # noqa: BLE001 — si no se puede mirar, se publica como siempre
        logger.warning(f"[instagram] no pude mirar si ya estaba publicado ({type(e).__name__})")
        return ""


def _historia(bloque: str, p: dict, hoy: date) -> None:
    """La portada del primer carrusel del día va a historias, como hasta ahora con la primera nota."""
    import carrusel_notas as CN
    if not CN._historia_activa():
        return
    try:
        from platforms import instagram
        from story_image import compose_carrusel_story
        tapa = next(_carpeta(hoy, bloque).glob("01.jpg"), None)
        if tapa:
            instagram.publish_story(compose_carrusel_story(tapa, fecha_larga(hoy).capitalize(), p["placas"], CN._site()))
    except Exception as e:  # noqa: BLE001
        logger.error(f"[instagram] historia de la portada FALLÓ: {e}")


def _publicar_lo_que_toca(st: dict, dia: dict, crudas: list, posts_folder: Path, hoy: date, ledger: set, ahora,
                          dormir, publicar, frenados_fn, historia) -> int:
    from publisher import _save_ledger
    salieron = 0
    for b, p in sorted(dia["bloques"].items(), key=lambda x: x[1]["hora"]):
        if p["estado"] != "pendiente":
            continue
        meta = datetime(hoy.year, hoy.month, hoy.day, p["hora"], tzinfo=TZ_AR)
        falta = (meta - ahora()).total_seconds()
        if falta > ESPERA_MAX_MIN * 60:
            break
        if falta < -TARDE_MIN * 60:
            p["estado"] = "tarde"
            logger.error(f"[instagram] {NOMBRES[b]} no salió a las {p['hora']}: ya pasaron más de {TARDE_MIN} minutos")
            continue
        if falta > 0:
            dormir(falta)
        if b in frenados_fn(hoy):
            p["estado"] = "frenado"
            logger.info(f"[instagram] {NOMBRES[b]}: lo frenó el editor")
            continue
        p["intentos"] = p.get("intentos", 0) + 1
        try:
            _rutas_al_dia(p, crudas, posts_folder)
            p["id"] = publicar(b, p, hoy)
        except Exception as e:  # noqa: BLE001 — un bloque que falla no frena a los otros
            logger.error(f"[instagram] {NOMBRES[b]} FALLÓ: {e}")
            if p["intentos"] >= MAX_INTENTOS:
                p["estado"] = "falló"
            guardar_estado(st)
            continue
        p["estado"], p["salio"] = "publicado", ahora().isoformat(timespec="seconds")
        salieron += 1
        ledger |= {n["key"] for n in p["notas"]}
        guardar_estado(st)                                   # tras cada posteo: un corte no lo repite
        _save_ledger(posts_folder, ledger)
        logger.info(f"[instagram] {NOMBRES[b]} OK, {len(p['notas'])} nota(s), {p.get('placas')} placas")
        if sum(x["estado"] == "publicado" for x in dia["bloques"].values()) == 1:
            historia(b, p, hoy)
    return salieron


def _avisar_x(crudas: list) -> None:
    """X sigue como hasta ahora: una nota cada 15 minutos desde que se arma el plan (distribuidor/x_sincro)."""
    import carrusel_notas as CN
    if not CN._plan_x_activo():
        return
    titulares = []
    for c in sorted(crudas, key=CN._orden):
        v, t, cuerpo = CN._parse_nota(c["docx"])
        titulares.append(CN._titular_placa_comun(v, t or c.get("titular") or c["title"], cuerpo))
    CN._avisar_plan_x(CN.plan_para_x(titulares, datetime.now(timezone.utc) + timedelta(seconds=CN._plan_adelanto_seg()), 900))


def correr(posts_folder: Path, dry_run: bool = False, ahora=None, dormir=time.sleep, publicar=None, mandar=None,
           frenados_fn=None, historia=None, insights=None, avisar_x=None, buscar=None, **para_preparar) -> dict:
    """Una pasada: mide lo que cumplió 48 horas, arma el plan si falta y publica el bloque de la hora. Desde las 22, el
    plan es el de MAÑANA y no se publica nada."""
    import carrusel_notas as CN
    from publisher import _load_ledger
    ahora = ahora or (lambda: datetime.now(TZ_AR))
    noche, st = de_noche(ahora()), leer_estado()
    hoy = ahora().date() + timedelta(days=1 if noche else 0)      # el día de la edición
    if not activo(hoy):
        logger.info(f"Los carruseles por categoría no corren para el {hoy.isoformat()}.")
        return st
    if not dry_run:
        n = medir(st, ahora(), insights)
        if n:
            logger.info(f"[medición] {n} carrusel(es) medidos a las 48 horas")
            guardar_estado(st)
    if hoy.weekday() >= 5:
        logger.info(f"{hoy.isoformat()} es fin de semana: no hay carruseles de la mañana (solo se mide).")
        return st
    crudas = (buscar or CN._find_notes)(posts_folder, hoy)
    if not crudas:
        logger.info(f"No están las notas del {hoy.isoformat()} en el Drive" + (": lo vuelve a mirar la corrida de las 6." if noche else "."))
        return st
    ledger, clave = _load_ledger(posts_folder), hoy.isoformat()
    dia = st["dias"].get(clave)
    salio_algo = dia and any(p["estado"] != "pendiente" and p["estado"] != "sin notas" for p in dia["bloques"].values())
    marca = huella(crudas)
    if dia is None or (dia.get("huella") != marca and not salio_algo):
        cambio = dia is not None
        if not noche and ahora().hour >= 12:
            logger.info("Ya pasaron las 12 y no hay plan: hoy no salen los carruseles de la mañana.")
            return st
        dia = st["dias"][clave] = dict(preparar(crudas, posts_folder, hoy, st, ledger, **para_preparar), huella=marca)
        hojas = {}
        for b, p in dia["bloques"].items():
            if not p["notas"]:
                continue
            try:
                hojas[b] = _hoja(placas(b, p["notas"], _carpeta(hoy, b)), _carpeta(hoy, b) / "hoja.jpg")
            except Exception as e:  # noqa: BLE001
                logger.error(f"no se pudieron armar las placas de {NOMBRES[b]}: {e}")
        if dry_run:
            return st
        guardar_estado(st)
        dia["mail"] = bool((mandar or _mandar)(armar_mail(dia, hoy, hojas, "mañana" if noche else "hoy", cambio)))
        guardar_estado(st)
    if dry_run or noche:
        return st
    if not dia.get("x"):                                      # X arranca a las 6, como siempre
        try:
            (avisar_x or _avisar_x)(crudas)
        except Exception as e:  # noqa: BLE001 — X nunca frena los carruseles
            logger.warning(f"[x] no pude dejar el plan: {e}")
        dia["x"] = True
        guardar_estado(st)
    _publicar_lo_que_toca(st, dia, crudas, posts_folder, hoy, ledger, ahora, dormir, publicar or publicar_bloque,
                          frenados_fn or frenados, historia or _historia)
    guardar_estado(st)
    return st
