"""python -m redes_entrevistas              publica el reel de esta hora, si toca
   python -m redes_entrevistas --hay-turno  sale con 0 si hay algo para publicar ahora (mira la
                                            copia local; lo usa distribuidor.yml para dispararlo)
   python -m redes_entrevistas --verificar  sólo comprueba las cuentas y muestra la cola
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import cola, meta

# De 6 a 23:59 el distribuidor pasa cada 20 minutos y dispara esto a la hora justa. De madrugada
# no pasa nadie: si queda cola, la corrida se queda esperando el turno siguiente.
PRIMERA_DEL_DISPARADOR = 6
MAXIMO = timedelta(hours=5)              # GitHub corta a las 6 h: antes le pasa la posta a otra


def _relevo() -> None:
    r = requests.post(f"{cola.API}/repos/{cola.REPO}/actions/workflows/redes_entrevistas.yml/"
                      "dispatches", headers=cola._cab(), json={"ref": "main"}, timeout=60)
    r.raise_for_status()


def hay_turno(carpeta: Path, ahora: datetime) -> bool:
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(carpeta.glob("*.json"))]
    cortada = any(d["estado"] == "publicando"
                  and ahora - (cola.fecha(d.get("tomada")) or ahora) > cola.CORTADA for d in docs)
    return cortada or bool(cola.situacion(docs, ahora)["listos"])


def main(args: list[str]) -> int:
    if "--hay-turno" in args:
        return 0 if hay_turno(Path(cola.CARPETA), datetime.now(cola.ZONA)) else 1

    from utils.config import get, load_config

    load_config()
    for clave in ("INSTAGRAM_ACCESS_TOKEN", "FACEBOOK_PAGE_ACCESS_TOKEN"):
        if os.environ.get("GITHUB_ACTIONS") and get(clave):
            print(f"::add-mask::{get(clave)}")
    if "--verificar" in args:
        meta.verificar_cuentas()
        docs = cola.leer()
        print(f"Cuentas: @{meta.CUENTA} en las dos. En la cola: "
              f"{sum(d['estado'] == 'pendiente' for d, _ in docs.values())} reel(s).")
        return 0

    inicio, errores = datetime.now(cola.ZONA), False
    while True:
        res = cola.pasada()
        errores = errores or bool(res.get("errores"))
        proximo, ahora = res["proximo"], datetime.now(cola.ZONA)
        print(f"{ahora:%H:%M} {res['accion']} {res.get('id', '')} · próximo: "
              f"{proximo.astimezone(cola.ZONA):%d/%m %H:%M}" if proximo else
              f"{ahora:%H:%M} {res['accion']} {res.get('id', '')} · cola vacía")
        if proximo is None or proximo.astimezone(cola.ZONA).hour >= PRIMERA_DEL_DISPARADOR:
            break
        if proximo - inicio > MAXIMO:
            _relevo()
            break
        time.sleep(max(5, (proximo - ahora).total_seconds() + 5))
    cola.limpiar()
    return 1 if errores else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
