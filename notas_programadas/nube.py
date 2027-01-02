"""Notas programadas que salen con la computadora apagada (2/1/2027, pedido del editor).

La computadora deja las notas en un paquete CIFRADO en GitHub (release `notas-programadas`: el repositorio es público y
nadie las puede leer antes de tiempo) y pone en marcha `notas_programadas.yml`, que espera y carga cada una a su hora.

    python -m notas_programadas.nube --subir CARPETA   cifra y deja el plan.json de esa carpeta con sus notas
    python -m notas_programadas.nube --esperar         (en la nube) espera y carga
    python -m notas_programadas.nube --probar          (en la nube) abre el paquete y prueba el ingreso; no deposita

El paquete se vuelve a mirar cada minuto: subirlo de nuevo cambia, suma o cancela notas sin reiniciar nada.
El registro de la corrida es público: solo dice la hora de cada nota, nunca el tema ni el texto.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import requests
from cryptography.fernet import Fernet

from notas_programadas import cargar as C

TAG, PAQUETE, RECIBOS = "notas-programadas", "notas.cifrado", "recibos.cifrado"
CADA = 60                        # segundos entre una mirada al paquete y la siguiente
HASTA = 330                      # minutos que espera una corrida (GitHub corta a las 6 h); después sigue otra
CERRADA = ("received", "processing", "failed", "vencida")


def _cofre() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("notas-programadas|" + C.clave()).encode()).digest()))


def dejar(nombre: str, datos: bytes) -> None:
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / nombre
        p.write_bytes(_cofre().encrypt(datos))
        C.gh("release", "upload", TAG, str(p), "--clobber")


def traer(nombre: str) -> bytes | None:
    """None si todavía no existe."""
    with tempfile.TemporaryDirectory() as t:
        try:
            C.gh("release", "download", TAG, "--pattern", nombre, "--dir", t)
        except subprocess.CalledProcessError as e:
            if "no assets match" in (e.stderr or ""):
                return None
            raise
        return _cofre().decrypt((Path(t) / nombre).read_bytes())


def empaquetar(carpeta: Path) -> bytes:
    """Solo lo que está en `notas` del plan: las canceladas y las que esperan no viajan."""
    antes, C.AQUI = C.AQUI, Path(carpeta)
    try:
        p = C.plan()
        if p.get("autorizado") is not True or not C.revisar():
            raise SystemExit("El plan no está autorizado o le falta algo: no se sube.")
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("plan.json", json.dumps({"autorizado": True, "notas": p["notas"]}, ensure_ascii=False))
            for n in p["notas"]:
                for a in [C.AQUI / n["carpeta"] / "nota.txt", *C.leer(n)["archivos"]]:
                    z.write(a, f"{n['carpeta']}/{a.name}")
        return b.getvalue()
    finally:
        C.AQUI = antes


def abrir(datos: bytes, destino: Path) -> None:
    for x in destino.iterdir():
        if x.is_dir():
            shutil.rmtree(x)
    with zipfile.ZipFile(io.BytesIO(datos)) as z:
        z.extractall(destino)


def esperar(ahora=datetime.now, dormir=time.sleep, hacer=C.cargar, bajar=traer, subir=dejar) -> tuple[int, bool]:
    """(cuántas salieron mal, ¿quedan notas para otra corrida?)"""
    C.AQUI = Path(tempfile.mkdtemp())
    empezo, mal, sin_paquete = ahora(), 0, 0
    previos = bajar(RECIBOS)
    if previos:
        (C.AQUI / "recibos.json").write_bytes(previos)
    while True:
        try:
            datos = bajar(PAQUETE)
            if datos is None:
                C.decir("No hay ningún paquete de notas.")
                return mal, False
            abrir(datos, C.AQUI)
            sin_paquete = 0
        except Exception as e:  # noqa: BLE001 — un corte de GitHub: se sigue con el último paquete que se leyó
            sin_paquete += 1
            C.decir(f"no pude mirar el paquete ({type(e).__name__})")
            if not (C.AQUI / "plan.json").exists():
                if sin_paquete >= 10:
                    raise
                dormir(CADA)
                continue
        p, hechas = C.plan(), C.recibos()
        quedan = sorted((n for n in p["notas"] if hechas.get(n["carpeta"], {}).get("estado") not in CERRADA),
                        key=lambda n: n["sale"]) if p.get("autorizado") is True else []
        if not quedan:
            C.decir("No quedan notas por cargar.")
            return mal, False
        n = quedan[0]
        sale = datetime.strptime(n["sale"], "%Y-%m-%d %H:%M")
        if ahora() < sale - timedelta(minutes=C.ANTES):
            if ahora() - empezo > timedelta(minutes=HASTA):
                C.decir(f"Quedan {len(quedan)}: sigue la corrida siguiente.")
                return mal, True
            dormir(CADA)
            continue
        if ahora() > sale + timedelta(minutes=C.TARDE):
            r = {"estado": "vencida"}
        else:
            for vuelta in range(3):
                try:
                    r = hacer(n)
                except requests.RequestException as e:      # pudo haber entrado: el mismo id evita el doble depósito
                    r = {"estado": "processing", "texto": type(e).__name__}
                except Exception as e:  # noqa: BLE001
                    r = {"estado": "failed", "texto": type(e).__name__}
                if r.get("estado") == "received" or vuelta == 2:
                    break
                dormir(CADA)
            r["estado"] = r.get("estado") or "failed"
        mal += r["estado"] != "received"
        C.anotar(n["carpeta"], r)
        C.decir(f"nota de las {n['sale'][-5:]} → {r['estado']} {r.get('id', '')}")
        for _ in range(3):
            try:
                subir(RECIBOS, (C.AQUI / "recibos.json").read_bytes())
                break
            except Exception as e:  # noqa: BLE001
                C.decir(f"no pude guardar el recibo ({type(e).__name__})")
                dormir(CADA)


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--subir", type=Path)
    a.add_argument("--esperar", action="store_true")
    a.add_argument("--probar", action="store_true")
    o = a.parse_args()
    if o.subir:
        datos = empaquetar(o.subir)
        try:
            C.gh("release", "view", TAG, "--json", "tagName")
        except subprocess.CalledProcessError:
            C.gh("release", "create", TAG, "--prerelease", "--title", "Notas programadas (cifrado)",
                 "--notes", "Uso interno: paquete cifrado de notas con horario.")
        dejar(PAQUETE, datos)
        C.decir("paquete cifrado y subido")
        return 0
    if o.probar:
        C.AQUI = Path(tempfile.mkdtemp())
        datos = traer(PAQUETE)
        if datos is None:
            C.decir("No hay paquete.")
            return 1
        abrir(datos, C.AQUI)
        notas = C.plan()["notas"]
        for n in notas:
            d = C.leer(n)
            C.decir(f"nota de las {n['sale'][-5:]}: {len(d['archivos'])} archivo(s), bien")
        return 0 if notas and C.conexion() else 1
    if o.esperar:
        mal, falta = esperar()
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write(f"falta={'si' if falta else 'no'}\n")
        return 1 if mal else 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
