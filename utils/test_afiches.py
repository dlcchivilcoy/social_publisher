# -*- coding: utf-8 -*-
"""La placa de un AFICHE en los carruseles (16/12/2026): apaisado → placa con titular; vertical o cuadrado → solo.

    python utils/test_afiches.py
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from PIL import Image  # noqa: E402

import carrusel_notas as CN  # noqa: E402
import story_image as SI  # noqa: E402
import transcriber as TR  # noqa: E402
from utils import gemini  # noqa: E402

fallas, total = [], 0


def chequear(nombre, condicion):
    global total
    total += 1
    print(("OK " if condicion else "MAL") + " " + nombre)
    if not condicion:
        fallas.append(nombre)


T = Path(tempfile.mkdtemp(prefix="afiches_"))
VERDE = (0, 160, 60)


def imagen(nombre, w, h):
    Image.new("RGB", (w, h), VERDE).save(T / f"{nombre}.png")
    return T / f"{nombre}.png"


apaisado, vertical, cuadrado = imagen("apaisado", 1280, 720), imagen("vertical", 1080, 1920), imagen("cuadrado", 800, 800)
chico, foto = imagen("chico", 416, 473), imagen("foto", 1080, 1920)
preguntas = []


def ia(p, *a, **k):
    preguntas.append(Path(p).stem)
    return Path(p).stem != "foto"


gemini.es_placa_armada = ia

# --- la regla -------------------------------------------------------------------------------------------
chequear("apaisado 16:9: con placa", not CN.portada_sin_placa(apaisado))
chequear("apaisado: ni siquiera le pregunta a la IA", preguntas == [])
chequear("vertical 9:16: sin placa", CN.portada_sin_placa(vertical))
chequear("cuadrado: sin placa", CN.portada_sin_placa(cuadrado))
chequear("una FOTO vertical (no es afiche): con placa, como siempre", not CN.portada_sin_placa(foto))
CN.portada_sin_placa(vertical)
chequear("la IA mira cada imagen una sola vez", preguntas.count("vertical") == 1)
os.environ["AFICHE_SIN_PLACA"] = "0"
chequear("AFICHE_SIN_PLACA=0: todos con placa", not CN.portada_sin_placa(vertical))
os.environ.pop("AFICHE_SIN_PLACA")


# --- las portadas ---------------------------------------------------------------------------------------
def portada(img, clave, **k):
    n = {"image": str(img), "key": f"prueba-{clave}"}
    laminas = [{"titulo": "Dato", "texto": "Un texto de la nota para la lámina."}]
    return Image.open(CN._carrusel_explicativo(n, "Cultura", "Llega el festival de jazz a Chivilcoy", ["Texto."], "",
                                               "sitio.com", escribir=lambda *a: laminas, **k)[0]).convert("RGB")


def verde(px):
    return all(abs(a - b) < 12 for a, b in zip(px, VERDE))


_p = portada(apaisado, "ap")
_f = SI.AFICHE_FRANJA
chequear("apaisado: la franja del logo queda arriba y no pisa el afiche",
         not verde(_p.getpixel((540, 20))) and all(verde(_p.getpixel((x, _f + 12))) for x in (20, 200, 540, 1060)))
chequear("apaisado: el afiche va entero, de borde a borde", verde(_p.getpixel((1070, _f + 590))))
chequear("apaisado: abajo está la placa con el titular", not verde(_p.getpixel((540, 1000))) and _p.size == (1080, 1350))
chequear("vertical: la imagen sola ocupa todo el alto", all(verde(portada(vertical, "ve").getpixel((540, y))) for y in (5, 675, 1345)))
_c = portada(cuadrado, "cu")
chequear("cuadrado: la imagen sola, entera y centrada", verde(_c.getpixel((5, 675))) and verde(_c.getpixel((1075, 675))))
chequear("un afiche chico se agranda hasta llenar el cuadro", verde(portada(chico, "ch").getpixel((10, 675))))
chequear("una foto vertical conserva su placa", not verde(portada(foto, "fo").getpixel((1000, 900))))
_casi = imagen("casi", 1250, 1000)
chequear("apaisado casi cuadrado: se achica entero y deja lugar al titular",
         not verde(portada(_casi, "ca").getpixel((540, _f + SI.AFICHE_ALTO_MAX + 60))))

# --- Facebook, corresponsales y carrusel con videos --------------------------------------------------------
CN._titular_placa_comun = lambda v, t, c: t
chequear("Facebook: el afiche vertical sale solo", CN._placa_fb({"image": vertical, "key": "a"}, "", "Un titular", [], 0) is None)
chequear("Facebook: el apaisado sale con la placa", CN._placa_fb({"image": apaisado, "key": "a"}, "", "Un titular", [], 0) is not None)
_lam = [{"titulo": "Dato", "texto": "Un texto de la nota para la lámina."}]
_c1 = TR._placas_carrusel_corr([apaisado], "c1", "Cultura", "Un titular", "Texto de la nota.", "", "claro", laminas=_lam)
_c2 = TR._placas_carrusel_corr([vertical], "c2", "Cultura", "Un titular", "Texto de la nota.", "", "claro", laminas=_lam)
chequear("corresponsales: el apaisado lleva la placa", not verde(Image.open(_c1[0]).convert("RGB").getpixel((540, 1000))))
chequear("corresponsales: el vertical va solo", verde(Image.open(_c2[0]).convert("RGB").getpixel((540, 1000))))
TR._laminas_mixto = lambda *a, **k: list(_lam)
_m1 = TR._placas_mixto([(vertical, False), (foto, False)], "prueba-m1", "Cultura", "Un titular", "Texto.", "", "claro")
_m2 = TR._placas_mixto([(apaisado, False), (foto, False)], "prueba-m2", "Cultura", "Un titular", "Texto.", "", "claro")
chequear("carrusel con videos: el vertical va solo", verde(Image.open(_m1[0][0]).convert("RGB").getpixel((540, 1000))))
chequear("carrusel con videos: el apaisado, con la placa",
         not verde(Image.open(_m2[0][0]).convert("RGB").getpixel((540, 1000))) and len(_m2) == len(_m1))

# --- corresponsales: las demás fotos del envío ----------------------------------------------------------------
_tres = [{"titulo": f"Dato {i}", "texto": f"Texto {i} de la nota, para la lámina."} for i in (1, 2, 3)]


def solo_afiche(p):
    im = Image.open(p).convert("RGB")
    return verde(im.getpixel((540, 675))) and verde(im.getpixel((540, 1000))) and verde(im.getpixel((880, 675)))


def corr(fotos, clave, laminas=_tres):
    return [p for p in TR._placas_carrusel_corr(fotos, clave, "Cultura", "Un titular", "Texto.", "", "claro", laminas=laminas)]


_v2, _v3 = imagen("vertical2", 1080, 1920), imagen("cuadrado2", 900, 900)
_r = corr([foto, vertical, apaisado], "c3")
chequear("adentro, el afiche vertical va solo y ninguna lámina se pierde (portada + afiche + 3 láminas)",
         len(_r) == 5 and [solo_afiche(p) for p in _r] == [False, True, False, False, False])
_im = Image.open(_r[2]).convert("RGB")
chequear("adentro, el apaisado va entero debajo del logo y con el texto",
         not verde(_im.getpixel((540, 20))) and verde(_im.getpixel((20, _f + 12))) and not verde(_im.getpixel((540, 1000))))
_r = corr([foto, _v2, _v3], "c4")
chequear("dos afiches adentro: los dos solos", [solo_afiche(p) for p in _r][:3] == [False, True, True] and len(_r) == 6)
_nueve = [{"titulo": f"Dato {i}", "texto": f"Texto {i} de la nota, para la lámina."} for i in range(9)]
chequear("nunca más de 10 placas", len(corr([foto, vertical], "c5", _nueve)) == 10)
chequear("sin afiches: una lámina por foto, como siempre", len(corr([foto, foto], "c6")) == 4)
TR._laminas_mixto = lambda *a, **k: [dict(l) for l in _tres]
_m3 = TR._placas_mixto([(foto, False), (vertical, False), (apaisado, False)], "prueba-m3", "Cultura", "Un titular", "Texto.", "", "claro")
chequear("con videos: el afiche de adentro va solo y quedan las 3 láminas",
         len(_m3) == 5 and [solo_afiche(p) for p, _ in _m3].count(True) == 1)

print(f"\n--- {total - len(fallas)}/{total} correctos ---")
sys.exit(1 if fallas else 0)
