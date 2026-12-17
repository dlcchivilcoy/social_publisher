"""El carrusel de un corresponsal en Facebook (16/12/2026): la foto es la PORTADA del carrusel de Instagram.

    PYTHONPATH=. python utils/test_corresponsal_fb.py      (sin red: Instagram y Facebook son falsos)
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from PIL import Image

import transcriber as T

tmp = Path(tempfile.mkdtemp())
T.WORK_DIR = tmp
foto, portada, lamina = tmp / "foto.jpg", tmp / "portada.jpg", tmp / "lamina.jpg"
Image.new("RGB", (1600, 900), (0, 160, 0)).save(foto)
Image.new("RGB", (1080, 1350), (200, 0, 0)).save(portada)
Image.new("RGB", (1080, 1350), (0, 0, 200)).save(lamina)

enviados, ig = [], []
T.facebook.publish = lambda texto, jpg: enviados.append((texto, Image.open(jpg).copy())) or {"id": "F1"}
T.instagram.publish_carousel = lambda caption, placas, **k: ig.append(list(placas)) or {"id": "I1"}
mal = 0


def chequear(nombre, cond):
    global mal
    mal += 0 if cond else 1
    print(("  ok   " if cond else "  MAL  ") + nombre)


def publicar(placas):
    enviados.clear()
    estado, fila = {}, {"file": "corr_prueba"}
    T._publicar_carrusel_corr(placas, foto, "Texto de la nota", "https://x/n/nota", ("instagram", "facebook"), estado, fila)
    return estado, fila


os.environ.pop("CORR_FB_PLACA", None)
estado, fila = publicar([str(portada), str(lamina)])
im = enviados[0][1]
chequear("en Facebook sale la misma portada que en Instagram", im.size == (1080, 1350) and im.getpixel((500, 500))[0] > 150
         and ig[0][0] == str(portada))
chequear("con el texto y el link de la nota", "Texto de la nota" in enviados[0][0] and "/n/nota" in enviados[0][0])
chequear("queda anotado", estado == {"instagram": "ok", "facebook": "ok"} and fila["fb_post_id"] == "F1")
# La portada propia de Facebook: la misma, sin «Deslizá» ni número.
from utils import gemini  # noqa: E402
gemini.es_placa_armada = lambda f: False
pf = T._portada_fb_corr([foto], "prueba", "Bomberos", "Un titular de prueba", "El texto de la nota.", "La bajada", "claro")
chequear("arma la portada de Facebook con la foto y el titular", pf and Image.open(pf).size == (1080, 1350))
enviados.clear()
T._publicar_carrusel_corr([str(lamina)], foto, "T", "https://x/n/nota", ("facebook",), {}, {"file": "corr_prueba"}, pf)
chequear("y es la que sale en Facebook", enviados and enviados[0][1].tobytes()[:3000] != Image.open(lamina).tobytes()[:3000])
chequear("si no se puede armar, va la de Instagram", T._portada_fb_corr([tmp / "no.jpg"], "x", "", "T", "", "", "claro") is None)
os.environ["CORR_FB_PLACA"] = "0"
publicar([str(portada), str(lamina)])
chequear("CORR_FB_PLACA=0 vuelve a la foto del vecino", enviados[0][1].getpixel((500, 500))[1] > 100)
os.environ.pop("CORR_FB_PLACA")
estado, _ = publicar([])
chequear("sin placas, la foto del vecino", estado["facebook"] == "ok" and enviados[0][1].getpixel((500, 500))[1] > 100)
print("todo bien" if not mal else f"{mal} mal")
sys.exit(1 if mal else 0)
