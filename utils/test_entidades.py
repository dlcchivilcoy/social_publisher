# -*- coding: utf-8 -*-
"""Las tildes en código («Moquehu&aacute;», 29/12/2026) no salen publicadas.

    python utils/test_entidades.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import requests  # noqa: E402
import carrusel_notas as CN  # noqa: E402
import story_image as SI  # noqa: E402
from platforms import facebook as FB  # noqa: E402
from platforms import instagram as IG  # noqa: E402
from utils import entidades as E  # noqa: E402
from utils import gemini as G  # noqa: E402
from utils import titulares_placa as TP  # noqa: E402

ok = total = 0
MAL = "Social Moquehu&aacute; venci&oacute; por penales a Independiente y pas&oacute; a la final"
BIEN = "Social Moquehuá venció por penales a Independiente y pasó a la final"


def chequear(nombre, cond):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("OK    " if cond else "FALLA ") + nombre)


def respuesta(texto):
    r = requests.Response()
    r.status_code = 200
    r._content = json.dumps({"candidates": [{"content": {"parts": [{"text": texto}]}}]}).encode()
    return r


chequear("tildes, eñe, comillas y dobles", E.texto("a&ntilde;o &quot;s&iacute;&quot;&nbsp;pas&amp;oacute; &#243;") == 'año "sí" pasó ó')
chequear("lo normal y las direcciones quedan igual", all(E.texto(t) == t for t in (
    "Pérez & Hijos; y más", "https://x.com/?a=1&copy=2&lang=es", "R&B", "")))
chequear("no toca rutas ni números", E.todo([Path("a&aacute;"), 3, None]) == [Path("a&aacute;"), 3, None])

# El caso real, por el camino de siempre: titular largo → Gemini → placa.
_post = G.requests.post
G.requests.post = lambda *a, **k: respuesta(json.dumps({"titular": MAL}))
try:
    chequear("el titular del 29/12 sale bien de Gemini", G.titular_placa("FÚTBOL", "x" * 130, "nota", api_key="k", model="m",
                                                                          key_pool=["k"]) == BIEN)
    G.requests.post = lambda *a, **k: respuesta('{"titular": "Dijo &quot;s\\u0026iacute;&quot; y pas&oacute;"}')
    r = G._generate("m", {}, "k", key_pool=["k"])
    chequear("una comilla en código no rompe el JSON",
             json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"]) == {"titular": 'Dijo "sí" y pasó'})
    G.requests.post = lambda *a, **k: respuesta("Venci&oacute; &quot;bien&quot;")
    r = G._generate("m", {}, "k", key_pool=["k"])
    chequear("una respuesta en texto suelto también", r.json()["candidates"][0]["content"]["parts"][0]["text"] == 'Venció "bien"')
finally:
    G.requests.post = _post

# Las placas: aunque el texto llegue mal, se dibuja igual que el bueno.
from PIL import Image  # noqa: E402
import tempfile  # noqa: E402
_foto = Path(tempfile.mkdtemp()) / "f.jpg"
Image.new("RGB", (1200, 800), (40, 90, 40)).save(_foto)
_a = Path(SI.compose_carrusel_slide(_foto, "FÚTBOL LOCAL", BIEN)).read_bytes()
_b = Path(SI.compose_carrusel_slide(_foto, "F&Uacute;TBOL LOCAL", MAL)).read_bytes()
chequear("la placa sale igual que con el titular bien escrito", _a == _b)

# Las redes: el texto que se manda va limpio.
mandado = []


class _Req:
    def __getattr__(self, n):
        return getattr(requests, n)

    @staticmethod
    def post(url, **k):
        mandado.append(k.get("data"))
        r = requests.Response()
        r.status_code, r._content = 200, b'{"id": "1"}'
        return r


_fr, _fg, FB.requests, FB.get = FB.requests, FB.get, _Req(), lambda *a: "1"
try:
    FB.publish(MAL, _foto)
finally:
    FB.requests, FB.get = _fr, _fg
chequear("Facebook recibe el texto bien", mandado[0]["message"] == BIEN)
_orig, visto = IG._publish.__globals__["_sin_etiquetas_si_falla"], []
IG._publish.__globals__["_sin_etiquetas_si_falla"] = lambda hacer, et, que: hacer(et)
_pc = IG._publish.__globals__["_publish_carousel"]
IG._publish.__globals__["_publish_carousel"] = lambda caption, *a, **k: visto.append(caption)
try:
    IG.publish_carousel("📰 " + MAL, [_foto])
finally:
    IG._publish.__globals__["_sin_etiquetas_si_falla"], IG._publish.__globals__["_publish_carousel"] = _orig, _pc
chequear("Instagram recibe el texto bien", visto == ["📰 " + BIEN])


class _GitHub:                                            # ya anotado mal por la otra corrida
    @staticmethod
    def get(url, **k):
        import base64
        r = requests.Response()
        r.status_code = 200
        cuerpo = json.dumps({"fecha": "2026-12-29", "titulares": {"t": MAL}}).encode()
        r._content = json.dumps({"sha": "x", "content": base64.b64encode(cuerpo).decode()}).encode()
        return r


import os  # noqa: E402
os.environ.update(GITHUB_TOKEN="x", GITHUB_REPOSITORY="a/b")
chequear("el titular que anotó mal la otra corrida también se limpia",
         TP.compartido("t", lambda: "otro", http=_GitHub, hoy="2026-12-29") == BIEN)

print(f"--- {ok}/{total} correctos ---")
sys.exit(ok != total)
