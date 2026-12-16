# -*- coding: utf-8 -*-
"""El mismo titular de placa en Instagram y Facebook (16/12/2026), con un GitHub de mentira.

    python utils/test_titulares_placa.py
"""
import base64
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

import carrusel_notas as CN  # noqa: E402
from utils import titulares_placa as TP  # noqa: E402

fallas, total = [], 0


def chequear(nombre, ok):
    global total
    total += 1
    print(("OK  " if ok else "MAL ") + nombre)
    if not ok:
        fallas.append(nombre)


class R:
    def __init__(self, codigo, datos=None):
        self.status_code, self._d = codigo, datos or {}

    def json(self):
        return self._d


class GitHub:
    """Guarda el archivo con su versión: rechaza (409) si el sha no es el último."""
    def __init__(self):
        self.version, self.texto, self.antes_de_guardar, self.caido = 0, "", None, False

    def get(self, *a, **k):
        if self.caido:
            raise OSError("sin red")
        if not self.version:
            return R(404)
        return R(200, {"sha": str(self.version), "content": base64.b64encode(self.texto.encode()).decode()})

    def put(self, url, json=None, **k):
        if self.antes_de_guardar:
            f, self.antes_de_guardar = self.antes_de_guardar, None
            f()
        if (json.get("sha") or "0") != str(self.version):
            return R(409)
        self.version += 1
        self.texto = base64.b64decode(json["content"]).decode()
        return R(200)


HOY = "2026-12-17"
os.environ.pop("GITHUB_TOKEN", None)
chequear("sin GitHub (local): cada uno el suyo", TP.compartido("largo", lambda: "A", http=None) == "A")
os.environ.update(GITHUB_TOKEN="x", GITHUB_REPOSITORY="a/b")
g = GitHub()
chequear("el primero escribe el suyo", TP.compartido("largo", lambda: "El de Instagram", g, HOY) == "El de Instagram")
chequear("el segundo usa ese y no llama a la IA",
         TP.compartido("largo", lambda: 1 / 0, g, HOY) == "El de Instagram")
chequear("otra nota se suma sin pisar", TP.compartido("otra", lambda: "B", g, HOY) == "B"
         and len(json.loads(g.texto)["titulares"]) == 2)
chequear("al día siguiente empieza de cero", TP.compartido("largo", lambda: "Nuevo", g, "2026-12-18") == "Nuevo"
         and list(json.loads(g.texto)["titulares"]) == ["largo"])

g = GitHub()
g.antes_de_guardar = lambda: TP.compartido("largo", lambda: "El de Instagram", g, HOY)
chequear("las dos a la vez: gana la que guardó primero",
         TP.compartido("largo", lambda: "El de Facebook", g, HOY) == "El de Instagram")
g.caido = True
chequear("GitHub caído: no frena nada", TP.compartido("largo", lambda: "Propio", g, HOY) == "Propio")

TP.compartido = lambda t, escribir: "COMÚN"
chequear("un titular que entra en la placa va tal cual", CN._titular_placa_comun("", "Titular corto", []) == "Titular corto")
chequear("uno largo usa el compartido", CN._titular_placa_comun("", "palabra " * 20, []) == "COMÚN")

print(f"\n--- {total - len(fallas)}/{total} correctos ---")
sys.exit(1 if fallas else 0)
