# -*- coding: utf-8 -*-
"""Las SUBCATEGORÍAS de las notas del diario para los carruseles de la mañana (31/12/2026, pedido del editor: «aplicá
más subcategorías, porque puede haber robos, incendios, asesinatos, hurtos, economía, sociedad, aumentos, bonos,
tránsito, municipio, paros, manifestaciones, jubilaciones, PAMI, ANSES, bancos… y que esas ingresen en Locales A y B»).

Cada una dice cómo se llama en la placa, si es policial y de qué familia es (las notas de una misma familia van juntas).
Primero decide la IA con la edición entera, en una sola llamada; si no contesta, las palabras clave de acá abajo."""
import re
import unicodedata

from utils.logger import get_logger

logger = get_logger("subcategorias")

# clave: (nombre en la placa, familia, palabras clave). La familia «policial» va siempre primero al bloque B.
SUB = {
    "asesinato": ("Asesinato", "policial", r"asesin|homicidi|femicidi|crimen de|mataron a"),
    "violencia_genero": ("Violencia de género", "policial", r"violencia de genero|violencia familiar|perimetral|violencia machista"),
    "abuso": ("Abuso", "policial", r"abuso sexual|integridad sexual|grooming"),
    "ataque": ("Ataque", "policial", r"apunal|baleado|a los tiros|agredi|golpiza|una pelea|brutal ataque"),
    "accidente": ("Accidente", "policial", r"accidente|choque|chocaron|colision|volco|vuelco|despiste|siniestros? vial|motociclista herid"),
    "incendio": ("Incendio", "policial", r"incendi|se prendio fuego|las llamas|principio de incendio"),
    "robo": ("Robo", "policial", r"\brobo|\brobaron|asalt|entradera|escruche|motos? robad|sustraccion|raids? delictiv"),
    "hurto": ("Hurto", "policial", r"\bhurto|sustraid"),
    "drogas": ("Drogas", "policial", r"narco|estupefacient|cocaina|marihuana|droga incautad"),
    "estafa": ("Estafa", "policial", r"estafa|phishing|cuento del tio|defraud"),
    "desaparecido": ("Búsqueda", "policial", r"desaparecid|buscan a|paradero"),
    "justicia": ("Justicia", "policial", r"fiscalia|juicio oral|condenad|imputad|prision preventiva|ufi\b"),
    "operativo": ("Operativo", "policial", r"allanamiento|detenid|aprehendid|pedido de captura|operativo policial|secuestraron (?:una |dos )?moto"),
    "transito": ("Tránsito", "calle", r"transito|estacionamiento|alcoholemia|semaforo|licencia de conducir|ruta 5|ruta 30|autovia|seguridad vial"),
    "manifestacion": ("Reclamo", "calle", r"manifestacion|marcha|protesta|reclam|vecinos autoconvocados|asamblea vecinal"),
    "paro": ("Paro", "calle", r"\bparo\b|medida de fuerza|cese de actividades|sindicat|gremi|paritari"),
    "clima": ("Clima", "calle", r"alerta meteorolog|tormenta|temporal|ola de calor|granizo|pronostico"),
    "servicios": ("Servicios", "calle", r"corte de luz|corte de agua|cooperativa electrica|gas natural|cloaca|recoleccion de residuos|telemedicina"),
    "seguridad": ("Seguridad", "calle", r"guardia urbana|camaras de seguridad|patrull|prevencion del delito|pirotecnia"),
    "obras": ("Obras", "calle", r"\bobras?\b|pavimento|asfalto|inauguraron|refaccion|puesta en valor|licitacion"),
    "aumentos": ("Aumentos", "bolsillo", r"aumento|suba de|tarifa|precio del|inflacion|canasta basica"),
    "bonos": ("Bono", "bolsillo", r"\bbonos?\b|aguinaldo"),
    "jubilaciones": ("Jubilaciones", "bolsillo", r"jubilad|jubilacion|pensionad"),
    "pami": ("PAMI", "bolsillo", r"\bpami\b"),
    "anses": ("ANSES", "bolsillo", r"\banses\b|asignacion universal"),
    "bancos": ("Bancos", "bolsillo", r"\bbancos?\b|credicoop|cuenta dni|plazo fijo"),
    "empleo": ("Empleo", "bolsillo", r"empleo|desocupacion|despidos|puestos de trabajo"),
    "comercio": ("Comercio e industria", "bolsillo", r"cecoinse|camara de comercio|parque industrial|comerciantes|pymes?\b"),
    "economia": ("Economía", "bolsillo", r"econom|presupuesto|fiscal (?:e )?impositiva|tasas municipales|deuda"),
    "municipio": ("Municipio", "gobierno", r"municipalidad|municipio|intendente|britos|empleados municipales|secretari[ao] de"),
    "concejo": ("Concejo Deliberante", "gobierno", r"concejo deliberante|\bhcd\b|concejal|ordenanza|sesion"),
    "politica": ("Política", "gobierno", r"diputad|senador|peronis|radical|libertad avanza|\bucr\b|\bpro\b|fuerza patria|eleccion|candidat|frente grande|militancia"),
    "salud": ("Salud", "sociedad", r"hospital|salud|vacuna|medic[oa]|enfermer|dengue|prevencion de la"),
    "educacion": ("Educación", "sociedad", r"escuela|educa|egres|universi|\bcuch\b|jardin|colacion|docente|alumn|capacitacion|curso"),
    "discapacidad": ("Discapacidad e inclusión", "sociedad", r"discapacidad|inclusi|\bcud\b|talleres protegidos"),
    "solidaridad": ("Solidaridad", "sociedad", r"a beneficio|colecta|donacion|solidari|bomberos voluntarios"),
    "animales": ("Animales", "sociedad", r"veterinari|mascota|perros|castracion"),
    "ambiente": ("Ambiente", "sociedad", r"ambiente|reciclaj|arbolado|basural"),
    "religion": ("Religión", "sociedad", r"parroquia|iglesia|misa|sacerdote|virgen|adviento"),
    "localidades": ("Localidades", "sociedad", r"moquehua|gorostiaga|la rica|emilio ayarza|san sebastian|palemon huergo|ramon biaus"),
    "sociedad": ("Sociedad", "sociedad", r"vecin|barrio|adultos mayores|asociacion|club de leones|rotary"),
    "cultura": ("Cultura", "cultura", r"teatro|musica|museo|muestra|libro|novela|coro|arte|artista|milonga|folklor|cine|cultural"),
    "fiestas": ("Fiestas y paseos", "cultura", r"fiesta|festival|feria|circo|turismo|carnaval"),
    "historia": ("Historia", "cultura", r"aniversario|anos de historia|bicentenario|conmemor|homenaje|efemeride"),
    "opinion": ("Opinión", "cultura", r"^opinion|pedido de publicacion|reflexion|carta de lectores"),
}
FAMILIAS_B = ("calle", "bolsillo", "sociedad", "gobierno", "cultura")      # en qué orden completan el bloque B
DEPORTE = {"futbol": r"futbol|futsal|federal a|lichfa|liga chivilcoyana|torneo clausura|torneo apertura",
           "basquet": r"basquet|basketbol|liga nacional|liga federal|supercopa de campeones"}
# Lo rural que las reglas de la web no toman como «campo» y la IA puede confundir con un deporte (31/12/2026, el editor:
# «la nota de página 6 siempre va en campo/agro, no es deportes»).
TRADICION = re.compile(r"\bresero|jinetead|\bdomas?\b|destrezas? criolla|desfile (?:criollo|tradicional|gaucho)|"
                       r"\bgauch|tropilla|expo ?rural|sociedad rural|cabalgata")
_SCHEMA = {"type": "OBJECT", "required": ["notas"], "properties": {"notas": {"type": "ARRAY", "items": {
    "type": "OBJECT", "required": ["n", "subcategoria", "deporte", "campo"], "properties": {
        "campo": {"type": "BOOLEAN"},
        "n": {"type": "INTEGER"}, "subcategoria": {"type": "STRING", "enum": list(SUB)},
        "deporte": {"type": "STRING", "enum": ["no", "futbol", "basquet", "otro"]}}}}}}


def plano(t: str) -> str:
    t = unicodedata.normalize("NFD", (t or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def nombre(sub: str) -> str:
    return SUB.get(sub, SUB["sociedad"])[0]


def familia(sub: str) -> str:
    return SUB.get(sub, SUB["sociedad"])[1]


def es_policial(sub: str) -> bool:
    return familia(sub) == "policial"


def por_palabras(titulo: str, cuerpo: str = "") -> str:
    """La subcategoría por palabras clave: lo del título (con la volanta) pesa cuatro veces más que lo del cuerpo.
    Policial solo con una señal en el TÍTULO: una nota del Concejo que nombra un robo de pasada no es policial."""
    t, c = plano(titulo), plano(cuerpo)[:2500]
    mejor, puntos = "sociedad", 0
    for k, (_n, fam, rx) in SUB.items():
        en_t, en_c = len(re.findall(rx, t)), min(3, len(re.findall(rx, c)))
        if fam == "policial" and not en_t:
            continue
        p = 4 * en_t + en_c
        if p > puntos:
            mejor, puntos = k, p
    return mejor


def deporte_por_palabras(titulo: str, cuerpo: str = "") -> str:
    """«futbol», «basquet», «otro» o «no». Quién es deporte lo dicen las reglas de la web (utils/secciones)."""
    from utils import secciones
    if secciones.por_reglas(titulo, cuerpo)[0] != secciones.DEPORTES:
        return "no"
    t, c = plano(titulo), plano(cuerpo)[:900]
    p = {k: 4 * len(re.findall(rx, t)) + len(re.findall(rx, c)) for k, rx in DEPORTE.items()}
    k = max(p, key=p.get)
    return k if p[k] else "otro"


_PROMPT = """Sos editor del diario La Campaña, de Chivilcoy. Clasificá cada nota de la edición de hoy.
Para cada una devolvé:
- subcategoria: DE QUÉ TRATA la nota, no lo que nombra de pasada. Las policiales (asesinato, violencia_genero, abuso,
  ataque, accidente, incendio, robo, hurto, drogas, estafa, desaparecido, justicia, operativo) son solo para HECHOS
  policiales, judiciales, accidentes o incendios. Un proyecto del Concejo es «concejo»; la obra de un partido, «politica»;
  estadísticas o reclamos por una ruta, «transito»; lo que hace el Municipio, «municipio» u «obras».
- deporte: «futbol» (también futsal y senior), «basquet», «otro» (cualquier otro deporte, o clubes en general) o «no».
- campo: true si trata del agro, la ganadería, el INTA, el clima para los cultivos, la vida rural o las fiestas y destrezas
  criollas (la Fiesta del Resero, una jineteada, un desfile gaucho). Eso NUNCA es deporte.
Devolvé todas las notas, con su número n.

"""


def es_campo(titulo: str, cuerpo: str = "") -> bool:
    """¿Es de campo? Las reglas de la web o, en el título, la tradición rural."""
    from utils import secciones
    return secciones.por_reglas(titulo, cuerpo)[0] == secciones.CAMPO or bool(TRADICION.search(plano(titulo)))


def clasificar(notas: list, pedir=None) -> list:
    """[{sub, deporte, campo}] (lo de campo nunca es deporte) en el orden de `notas` ([(titulo con volanta, cuerpo)]). Nunca lanza."""
    salida = [{"sub": por_palabras(t, c), "deporte": deporte_por_palabras(t, c), "campo": es_campo(t, c)} for t, c in notas]
    try:
        if pedir is None:
            from utils import gemini
            from utils.config import get
            key = gemini._clave_por_defecto()

            def pedir(texto):
                return gemini._post_json([{"text": texto}], key, get("GEMINI_MODEL") or gemini._MODELO_DEFAULT, _SCHEMA,
                                         key_pool=gemini._gemini_keys(key), razonamiento="low")
        texto = _PROMPT + "\n\n".join(f"n={i}. {t}\n{' '.join((c or '').split())[:700]}" for i, (t, c) in enumerate(notas, 1))
        n = 0
        for d in (pedir(texto) or {}).get("notas") or []:
            i = int(d.get("n") or 0) - 1
            if 0 <= i < len(salida) and d.get("subcategoria") in SUB and d.get("deporte") in ("no", "futbol", "basquet", "otro"):
                salida[i] = {"sub": d["subcategoria"], "deporte": d["deporte"],
                             "campo": salida[i]["campo"] or d.get("campo") is True}
                n += 1
        logger.info(f"subcategorías: {n} de {len(notas)} las decidió la IA")
    except Exception as e:  # noqa: BLE001 — nunca frena la publicación
        logger.warning(f"subcategorías: la IA no contestó ({e}); van las palabras clave")
    for x in salida:
        if x["campo"]:
            x["deporte"] = "no"
    return salida
