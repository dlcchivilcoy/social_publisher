"""Pruebas de los seis carruseles de la mañana por categoría (carruseles_categoria.py, 31/12/2026). Sin red."""
import base64
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import carruseles_categoria as K  # noqa: E402
from utils import colab_agro as CA  # noqa: E402
from utils import subcategorias as SC  # noqa: E402

fallas, total = [], 0


def ok(nombre, cond):
    global total
    total += 1
    print(("OK  " if cond else "MAL ") + nombre)
    if not cond:
        fallas.append(nombre)


# ---- 1. rotación
L = date(2027, 1, 4)
ok("arranca el lunes 4/1/2027", not K.activo(date(2027, 1, 1)) and K.activo(L))
os.environ["CARRUSEL_CATEGORIAS"] = "0"
ok("CARRUSEL_CATEGORIAS=0 lo apaga", not K.activo(L))
os.environ.pop("CARRUSEL_CATEGORIAS")
ok("semana 1: el orden pedido", K.horarios(1) == dict(zip(K.BLOQUES, K.HORAS)))
ok("semana 2: todos avanzan una hora y el de las 12 pasa a las 7",
   K.horarios(2) == {"campo": 8, "locales_a": 9, "locales_b": 10, "radio": 11, "deportes_a": 12, "deportes_b": 7})
ok("en 6 semanas cada categoría pasa por los 6 horarios",
   all({K.horarios(s)[b] for s in range(1, 7)} == set(K.HORAS) for b in K.BLOQUES) and K.horarios(7) == K.horarios(1))
ok("la semana va de lunes a domingo", [K.semana(L + timedelta(days=d)) for d in (0, 4, 7, 11, 14)] == [1, 1, 2, 2, 3])


# ---- 2. reparto
def n(titular, sub="sociedad", dep="no", radio=False, campo=False):
    return {"titular": titular, "sub": sub, "deporte": dep, "es_radio": radio, "es_campo": campo, "es_deporte": dep != "no"}


ED = [n("Robo en el centro", "robo"), n("Aumento de la luz", "aumentos"), n("Entrevista al intendente", "municipio", radio=True),
      n("Pagan el bono", "bonos"), n("Incendio en una casa", "incendio"), n("Muestra de arte", "cultura"),
      n("Cosecha de trigo", campo=True), n("Ganó Racing", dep="basquet"), n("Gol de Colón", dep="futbol"),
      n("Torneo de hockey", dep="otro"), n("Una de la página 7 de salud", "salud")]
r, s = K.repartir(ED)
ok("Campo es la p6: la última antes de deportes", r["campo"] == [6])
ok("lo policial va primero en B", r["locales_b"][:2] == [0, 4])
ok("robos, aumentos, bonos, salud y cultura entran en A o en B", {0, 1, 3, 4, 5, 10} == set(r["locales_a"] + r["locales_b"]))
ok("radio, fútbol y básquet, y el resto", (r["radio"], r["deportes_a"], r["deportes_b"]) == ([2], [7, 8], [9]))
ok("ninguna repetida y ninguna afuera", not s and len(sum(r.values(), [])) == len(ED))
ed2 = [n(f"Tema número {'abcdefghij'[i] * 9}", radio=i < 6) for i in range(7)] + [n("Soja", campo=True), n("Fútbol", dep="futbol")]
r, s = K.repartir(ed2)
ok("radio con más de 4: las que sobran van a su tema", r["radio"] == [0, 1, 2, 3] and {4, 5} <= set(r["locales_a"] + r["locales_b"]))
r, _ = K.repartir([n("Robo uno", "robo"), n("Choque dos", "accidente"), n("Hurto tres", "hurto"), n("Incendio cuatro", "incendio"),
                   n("Campo", campo=True), n("Fútbol", dep="futbol"), n("Otro partido", dep="futbol")])
ok("un día todo policial: A no queda vacío", len(r["locales_a"]) == 2 and len(r["locales_b"]) == 2)
r, _ = K.repartir([n("Robo", "robo"), n("Salud"), n("Campo", campo=True), n("Fútbol aaa", dep="futbol"),
                   n("Básquet bbb", dep="basquet"), n("Fútbol ccc", dep="futbol")])
ok("sin otros deportes: fútbol y básquet van separados", r["deportes_a"] == [3, 5] and r["deportes_b"] == [4])
r, s = K.repartir([n("Recuperaron una moto robada en el centro"), n("Otra cosa"), n("Recuperaron una moto robada en el centro."),
                   n("Campo", campo=True), n("Fútbol", dep="futbol")])
ok("la misma noticia dos veces va una sola", 2 not in sum(r.values(), []))
ok("nunca más de 4 por carrusel", all(len(v) <= 4 for v in K.repartir([n(f"Nota {c * 8}") for c in "abcdefghijkl"]
                                                                     + [n("Campo", campo=True), n("F", dep="futbol")])[0].values()))

# ---- 3. subcategorías
for t, sub in (("Robaron una moto en el barrio Norte", "robo"), ("Esclarecieron el hurto en un comercio", "hurto"),
               ("Se incendió un galpón: incendio en la ruta", "incendio"), ("PAMI: nuevos turnos", "pami"),
               ("ANSES: quiénes cobran hoy", "anses"), ("Paro de colectivos este jueves", "paro"),
               ("Bono para jubilados: cuándo se cobra el bono", "bonos"), ("Aumento de la tarifa eléctrica", "aumentos")):
    ok(f"por palabras: «{t}» → {sub}", SC.por_palabras(t) == sub)
ok("nombrar un robo de pasada no la hace policial", not SC.es_policial(SC.por_palabras("El Concejo aprobó la ordenanza", "tras un robo")))
ok("si la IA falla van las palabras", SC.clasificar([("Robaron una moto", "")], pedir=lambda t: 1 / 0)[0]["sub"] == "robo")
ok("si la IA inventa una subcategoría no se usa",
   SC.clasificar([("Robaron una moto", "")], pedir=lambda t: {"notas": [{"n": 1, "subcategoria": "ovnis", "deporte": "no"}]})[0]["sub"] == "robo")

for t in ("Cosecha de trigo y siembra de soja en la zona", "Chivilcoy palpita la XXX Fiesta del Resero", "Gran jineteada el domingo"):
    x = SC.clasificar([(t, "")], pedir=lambda _t: {"notas": [{"n": 1, "subcategoria": "sociedad", "deporte": "otro", "campo": False}]})[0]
    ok(f"lo de campo nunca es deporte, aunque la IA lo diga: «{t[:32]}»", x["campo"] and x["deporte"] == "no")
r, _ = K.repartir([n("Salud"), n("Robo", "robo"), n("Fiesta del Resero", campo=True), n("Fútbol", dep="futbol"), n("Básquet", dep="basquet")])
ok("la p6 va a Campo aunque sea la Fiesta del Resero", r["campo"] == [2])

# ---- 4. control de textos
F = "Hurto en Mitre y 94. La Policía identificó a un joven de 17 años. «Fue muy rápido lo que pasó», dijo Juan Pérez."
ok("un texto fiel pasa", K.problemas("La Policía identificó a un joven de 17 años en Mitre.", F) == [])
ok("un número que no está, no", K.problemas("Identificaron a un joven de 18 años", F))
ok("un nombre que no está, no", K.problemas("Lo contó Juan Gómez", F))
ok("una cita cambiada, no", K.problemas("Juan Pérez: «Fue lento todo lo que pasó»", F))
ok("robo donde dice hurto, no", K.problemas("Esclarecieron el robo", F))
ok("«Chivilcoy:» no va en la placa", K.sin_ciudad("Chivilcoy: el Concejo sesiona") == "El Concejo sesiona")

par = [dict(placa="A", resumen="B", volanta="", titular=t, cuerpo=["Uno. Dos."]) for t in ("Chivilcoy: primera", "Segunda")]
mal = K._verificar(par, pedir=lambda t: {"notas": [{"n": 1, "fiel": False, "motivo": "mezcla"}, {"n": 2, "fiel": True, "motivo": ""}]})
ok("la segunda revisión marca solo la que no es fiel", [x["titular"] for x, _m, _d in mal] == ["Chivilcoy: primera"])
K._al_original(par[0])
ok("y esa vuelve al texto de la redacción", (par[0]["placa"], par[0]["resumen"]) == ("Primera", "Uno. Dos."))
ok("un título largo se corta donde cierra la frase", K.titulo_entero("El intendente reconoció el trabajo de los empleados "
   "municipales y ratificó “el compromiso de la gestión con cada área y con los vecinos de toda la ciudad”")
   == "El intendente reconoció el trabajo de los empleados municipales")
ok("si la IA no contesta, no frena", K._verificar(par, pedir=lambda t: 1 / 0) == [])


# ---- 5. un día entero, con reloj de mentira
class Reloj:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def dormir(self, s):
        self.t += timedelta(seconds=s)


tmp = Path(tempfile.mkdtemp())
K.ESTADO = tmp / "estado.json"
(tmp / "ed").mkdir()
K._textos = lambda x: x.update(placa=x["titular"], resumen="Resumen.")
K._laminas = lambda x: x.update(laminas=[])
K.placas = lambda b, notas, carpeta: [tmp / "x.jpg"] * (1 + 2 * len(notas))
K._hoja = lambda rutas, destino: _jpg(destino)


def _jpg(destino):
    from PIL import Image
    destino.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (10, 10)).save(destino)
    return destino


K._carpeta = lambda hoy, b: tmp / b


def leer(crudas, clasificar=None, fecha=None):
    return [dict(x, key=x.get("key") or f"{fecha}|{i}.docx", docx=str(tmp / "ed" / f"{i}.docx"), image=str(tmp / "ed" / f"{i}.jpg"), page=0, volanta="",
                 cuerpo=["Texto."]) for i, x in enumerate(crudas)]


K.leer_notas = leer
salidas, mails, x_avisos, historias, buscados = [], [], [], [], []


def pasada(hora, minuto, dia=L, falla=(), freno=(), crudas=ED, **kw):
    reloj = Reloj(datetime(dia.year, dia.month, dia.day, hora, minuto, tzinfo=K.TZ_AR))

    def publicar(b, p, hoy):
        if b in falla:
            raise RuntimeError("Instagram caído")
        salidas.append((reloj.t.strftime("%H:%M"), b))
        return f"id-{b}"
    return K.correr(tmp / "ed", ahora=reloj, dormir=reloj.dormir, publicar=publicar, buscar=lambda _, fecha: buscados.append(fecha) or leer(crudas, fecha=fecha),
                    mandar=lambda m: mails.append(m) or True, frenados_fn=lambda hoy: set(freno),
                    historia=lambda *a: historias.append(a[0]), insights=lambda i: {"reach": 100, "views": 200},
                    avisar_x=x_avisos.append, preguntar=lambda *a: "¿Qué opinás?", verificar=lambda n: [], **kw)


pasada(6, 2)
ok("a las 6: arma el plan, manda UN mail, avisa a X y no publica", not salidas and len(mails) == 1 and len(x_avisos) == 1)
m = mails[0]
ok("el mail lleva los seis con su hoja", sum(p.get_content_type() == "image/jpeg" for p in m.walk()) == 6)
pasada(6, 50)
ok("a las 6:50 espera y publica 7:00 en punto", salidas == [("07:00", "campo")] and historias == ["campo"])
pasada(7, 0)
ok("la corrida de respaldo no repite", len(salidas) == 1 and len(mails) == 1)
pasada(7, 50, freno=("locales_a",))
ok("lo frenado no sale", len(salidas) == 1)
pasada(8, 50, falla=("locales_b",))
pasada(9, 1)
ok("si falla, la de respaldo lo intenta de nuevo", salidas[-1] == ("09:01", "locales_b"))
pasada(11, 0)
ok("si se perdió una hora, no sale tarde", salidas[-1] == ("11:00", "deportes_a") and "radio" not in [b for _h, b in salidas])
st = pasada(11, 50)
ok("a las 12 sale el último", salidas[-1] == ("12:00", "deportes_b"))
ok("quedan anotados los estados", {b: p["estado"] for b, p in st["dias"]["2027-01-04"]["bloques"].items()} == {
    "campo": "publicado", "locales_a": "frenado", "locales_b": "publicado", "radio": "tarde", "deportes_a": "publicado", "deportes_b": "publicado"})
cap = st["dias"]["2027-01-04"]["bloques"]["campo"]["caption"]
ok("el texto: categoría, fecha, pregunta y sitio, sin link de nota",
   cap.startswith("📰 CAMPO · Lunes 4 de enero") and "💬 ¿Qué opinás?" in cap and "/n/" not in cap)
st = pasada(6, 50, dia=L + timedelta(days=2))
ok("a las 48 h se mide una vez, solo lo que cumplió", "metricas" not in st["dias"]["2027-01-04"]["bloques"]["campo"])
st = pasada(7, 0, dia=L + timedelta(days=2))
b = st["dias"]["2027-01-04"]["bloques"]
ok("el de las 7 se mide a las 7 de dos días después", b["campo"]["metricas"]["horas"] == 48.0 and "metricas" not in b["locales_b"])
antes = len(salidas)
st = pasada(12, 0, dia=L + timedelta(days=5))
ok("el sábado mide y no publica", len(salidas) == antes and "metricas" in st["dias"]["2027-01-04"]["bloques"]["deportes_b"])
ok("si la edición llega después de las 12, no sale nada", "2027-01-08" not in pasada(13, 0, dia=date(2027, 1, 8))["dias"])

# La corrida de las 23 (31/12/2026): el mail de mañana sale la noche anterior.
for lista in (salidas, mails, x_avisos, historias, buscados):
    lista.clear()
D11, M12 = date(2027, 1, 11), date(2027, 1, 12)
st = pasada(23, 0, dia=D11)
ok("a las 23 busca la edición de mañana y arma ese plan", buscados == [M12] and "2027-01-12" in st["dias"] and "2027-01-11" not in st["dias"])
ok("manda el mail y no publica ni avisa a X", len(mails) == 1 and not salidas and not x_avisos and "de mañana" in mails[0]["Subject"]
   and "martes 12 de enero" in mails[0]["Subject"])
ok("los botones frenan los de esa fecha", K.ESTADO.is_file() and st["dias"]["2027-01-12"]["semana"] == 2)
pasada(6, 0, dia=M12)
ok("a las 6, si nada cambió, no manda otro mail; X arranca", len(mails) == 1 and len(x_avisos) == 1 and not salidas)
pasada(6, 50, dia=M12)
ok("a las 7 sale el que toca en la semana 2 (Deportes B)", salidas == [("07:00", "deportes_b")] and len(x_avisos) == 1)
M13 = date(2027, 1, 13)
pasada(23, 0, dia=M12, crudas=ED[:-1])
pasada(6, 0, dia=M13)
ok("si se agregó una nota después de las 23, a las 6 lo rehace y avisa", len(mails) == 3 and mails[-1]["Subject"].startswith("CAMBIARON"))
pasada(23, 0, dia=M13)
(tmp / "ed" / "0.docx").write_bytes(b"texto corregido")
st = pasada(6, 0, dia=date(2027, 1, 14))
ok("si se corrigió el texto de una nota, también", len(mails) == 5 and mails[-1]["Subject"].startswith("CAMBIARON"))
pasada(6, 50, dia=date(2027, 1, 14))
(tmp / "ed" / "0.docx").write_bytes(b"otra correccion")
pasada(7, 50, dia=date(2027, 1, 14))
ok("con el primero ya publicado el plan no se toca más", len(mails) == 5)
pasada(23, 0, dia=date(2027, 1, 14), crudas=[])
pasada(6, 0, dia=date(2027, 1, 15))
ok("si a las 23 no estaban las notas, el mail sale a las 6", len(mails) == 6 and "de hoy" in mails[-1]["Subject"])
antes = len(mails)
pasada(23, 0, dia=date(2027, 1, 15))
pasada(23, 0, dia=date(2027, 1, 16))
ok("viernes y sábado a la noche no prepara nada", len(mails) == antes)
pasada(23, 0, dia=date(2027, 1, 17))
ok("el domingo a la noche prepara el lunes", len(mails) == antes + 1 and "lunes 18" in mails[-1]["Subject"])
K.ESTADO.unlink()
pasada(23, 0, dia=date(2027, 1, 3))
ok("el domingo 3/1 a las 23 sale el primer mail, para el lunes 4", "lunes 4 de enero" in mails[-1]["Subject"] and len(mails) == antes + 2)
pasada(23, 0, dia=date(2026, 12, 30))
ok("antes de esa noche no hace nada", len(mails) == antes + 2)


import file_scanner as FS  # noqa: E402


class Fecha(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 31)


FS.date = Fecha
ok("el 31/12 a la noche encuentra la carpeta del 1 de enero", FS._folder_date("diario para viernes 1 de enero") == date(2027, 1, 1)
   and FS._folder_date("diario para 30 de diciembre") == date(2026, 12, 30))

# ---- 6. freno y repetidos
class GitHub:
    def __init__(self, choque=0):
        self.d, self.choque = None, choque

    def _r(self, code, d=None):
        return type("R", (), {"status_code": code, "json": lambda s: d, "raise_for_status": lambda s: None})()

    def get(self, *a, **k):
        return self._r(404) if self.d is None else self._r(200, {"content": self.d, "sha": "s"})

    def put(self, url, headers, json, timeout):
        if self.choque:
            self.choque -= 1
            return self._r(409)
        self.d = json["content"]
        return self._r(200)


os.environ.update(GITHUB_TOKEN="x", GITHUB_REPOSITORY="a/b")
K.time.sleep = lambda s: None
g = GitHub(choque=1)
ok("el botón frena uno, y reintenta si otro escribió a la vez", K.frenar("2027-01-04:radio", g) and K.frenados(L, g) == {"radio"})
K.frenar("2027-01-04:campo", g)
ok("dos frenos se suman", K.frenados(L, g) == {"radio", "campo"})
ok("lo frenado ayer no cuenta hoy", K.frenados(L + timedelta(days=1), g) == set())
ok("«todos» frena los seis", K.frenar("2027-01-05:todos", g) and K.frenados(date(2027, 1, 5), g) == set(K.BLOQUES))
ok("un pedido inválido no hace nada", not K.frenar("2027-01-04:x", g) and not K.frenar("", g))
p = {"caption": "📰 CAMPO · Lunes 4 de enero\n\nTexto\n\n👉 Deslizá"}
ok("si ya está en la cuenta no se repite", K.ya_esta(p, lambda: [{"id": 9, "caption": p["caption"] + " otro"}]) == "9")
la, lb = ({"caption": f"📰 LOCALES · Lunes 4 de enero\n\n📌 {x}\n\n👉 Deslizá"} for x in ("Sesionó el Concejo.", "Robaron una moto."))
ok("los dos de Locales no se confunden entre sí", K.ya_esta(lb, lambda: [dict(la, id=1)]) == "" and K.ya_esta(la, lambda: [dict(la, id=1)]) == "1")
ok("los dos dicen solo LOCALES", {K.titulo_portada(b, [n("Robo", "robo")]) for b in ("locales_a", "locales_b")} == {"LOCALES"})
ok("el de otro día no cuenta", K.ya_esta(p, lambda: [{"id": 9, "caption": "📰 CAMPO · Martes 5 de enero\n"}]) == "")

# ---- 6 bis. la portada de Locales lleva las fotos de todas sus notas
from PIL import Image  # noqa: E402

import story_image as SI  # noqa: E402

COLORES = [(200, 0, 0), (0, 160, 0), (0, 0, 200), (200, 200, 0)]
for formas in ([(4, 3), (3, 4)], [(9, 16), (16, 9), (4, 3)], [(4, 3)] * 4, [(9, 16)] * 4, [(3, 4), (16, 9), (4, 3), (1, 1)]):
    m = SI._mosaico_bloque([Image.new("RGB", (a * 60, b * 60), COLORES[i]) for i, (a, b) in enumerate(formas)], 1080, 480)
    area = [sum(1 for px in m.resize((108, 48), Image.NEAREST).getdata() if px == COLORES[i]) for i in range(len(formas))]
    ok(f"con {len(formas)} fotos se ven todas {formas}", m.size == (1080, 480) and min(area) > 108 * 48 * 0.05)

# ---- 7. la colaboración: solo la de Campo
os.environ.pop("COLAB_AGRO", None)
DIARIO = CA.DIARIO_IG if hasattr(CA, "DIARIO_IG") else ""
ok("Campo (p6) invita a agro aunque las demás colabs estén apagadas", CA.colaborador_para("x", DIARIO, p6=True) == CA.CUENTA_AGRO)
ok("las demás siguen sin invitar", CA.colaborador_para("Cosecha de trigo", DIARIO, siempre=True) == "")

print(f"\n{total - len(fallas)} de {total} bien" + (f"; fallan: {fallas}" if fallas else ""))
sys.exit(1 if fallas else 0)
