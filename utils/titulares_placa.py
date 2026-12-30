# -*- coding: utf-8 -*-
"""El MISMO titular de placa en Instagram y en Facebook (16/12/2026).

Los titulares muy largos los acorta la IA para que entren en la placa. El carrusel de Instagram (--notes-carousel) y
las notas de Facebook (--notes-web) corren a la vez en dos máquinas distintas, así que cada uno pedía el suyo y podían
salir distintos. Acá se ponen de acuerdo con un archivo del repo (state/titulares_placa.json): el primero que escribe
el titular de una nota lo deja anotado y el otro usa ese. GitHub rechaza la segunda escritura si el archivo cambió en
el medio (por el `sha`): en ese caso se vuelve a leer y gana el que ya estaba.

Sin GITHUB_TOKEN (corrida local) o si GitHub no contesta, cada uno usa el suyo: nunca frena la publicación."""
import base64
import json
import os
from datetime import date

from utils import entidades
from utils.logger import get_logger

logger = get_logger("titulares_placa")
RUTA = "state/titulares_placa.json"


def compartido(titular: str, escribir, http=None, hoy: str = "") -> str:
    """El titular de placa de `titular`: el que ya anotó la otra corrida de hoy o, si no hay, el de `escribir()`."""
    tok, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not (tok and repo):
        return escribir()
    if http is None:
        import requests as http
    url = f"https://api.github.com/repos/{repo}/contents/{RUTA}"
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    hoy, propio = hoy or date.today().isoformat(), ""
    try:
        for _intento in range(5):
            r = http.get(url, headers=h, params={"ref": "main"}, timeout=20)
            sha, titulares = None, {}
            if r.status_code == 200:
                sha = r.json().get("sha")
                try:
                    d = json.loads(base64.b64decode(r.json().get("content") or "").decode("utf-8"))
                    titulares = dict(d.get("titulares") or {}) if d.get("fecha") == hoy else {}
                except (ValueError, AttributeError):
                    titulares = {}                      # archivo roto: se escribe de nuevo
            elif r.status_code != 404:
                logger.warning(f"[placa] no pude leer los titulares compartidos (HTTP {r.status_code})")
                break
            if titulares.get(titular):
                titulares[titular] = entidades.texto(titulares[titular])
                logger.info(f"[placa] el mismo titular que en la otra red: «{titulares[titular]}»")
                return titulares[titular]
            propio = propio or entidades.texto(escribir())
            titulares[titular] = propio
            cuerpo = {"message": "Titulares de placa [skip ci]", "branch": "main",
                      "content": base64.b64encode(json.dumps({"fecha": hoy, "titulares": titulares}, ensure_ascii=False,
                                                             indent=1).encode("utf-8")).decode("ascii")}
            if sha:
                cuerpo["sha"] = sha
            p = http.put(url, headers=h, json=cuerpo, timeout=30)
            if p.status_code in (200, 201):
                return propio
            if p.status_code not in (409, 422):         # 409/422: la otra corrida escribió en el medio
                logger.warning(f"[placa] no pude anotar el titular compartido (HTTP {p.status_code})")
                break
    except Exception as e:  # noqa: BLE001 — esto nunca frena la publicación
        logger.warning(f"[placa] titulares compartidos: {e}")
    return propio or escribir()
