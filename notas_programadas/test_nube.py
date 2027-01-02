"""Pruebas de nube.py con reloj, depósito e ingreso simulados: no manda nada."""
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

os.environ["EDITORIAL_MCP_TOKEN"] = "clave-de-prueba-" * 4
from notas_programadas import cargar as C, nube as N  # noqa: E402

bien = mal = 0


def ver(que, ok):
    global bien, mal
    bien, mal = bien + bool(ok), mal + (not ok)
    print("ok  " if ok else "MAL ", que)


raiz = Path(tempfile.mkdtemp())
notas = []
for i, h in enumerate(("17:00", "18:00", "19:00", "20:00")):
    d = raiz / f"{i}-tema-reservado"
    d.mkdir()
    (d / "nota.txt").write_text(f"Nota {i}. " + "Texto con eñe: Ñandú. " * 6, encoding="utf-8")
    (d / "01.webp").write_bytes(b"RIFF0000WEBP" + bytes([i]) * 90)
    notas.append({"carpeta": d.name, "sale": f"2027-01-02 {h}", "lugar": "Chivilcoy", "habla": ""})


def paquete(lista, autorizado=True):
    (raiz / "plan.json").write_text(json.dumps({"autorizado": autorizado, "notas": lista,
                                                "canceladas": [{"carpeta": "secreta"}]}), encoding="utf-8")
    return N.empaquetar(raiz)


class M:
    """Un mundo de prueba: hora, depósito y notas que entraron."""
    def __init__(s, lista, hora="13:15"):
        s.t = datetime.strptime("2027-01-02 " + hora, "%Y-%m-%d %H:%M")
        s.dep, s.salieron, s.alpasar, s.cortes = {N.PAQUETE: paquete(lista)}, [], None, 0

    def dormir(s, x):
        s.t += timedelta(seconds=x)
        if s.alpasar:
            s.alpasar(s)

    def bajar(s, n):
        if s.cortes:
            s.cortes -= 1
            raise OSError("corte")
        return s.dep.get(n)

    def hacer(s, n):
        ok = "Ñandú" in C.leer(n)["texto"]
        s.salieron.append((n["sale"][-5:], s.t.strftime("%H:%M")))
        return {"estado": "received" if ok else "failed", "id": "x"}

    def correr(s, hacer=None):
        return N.esperar(lambda: s.t, s.dormir, hacer or s.hacer, s.bajar, s.dep.__setitem__)


SIN_18, DOS = paquete([notas[0], notas[2], notas[3]]), paquete(notas[:2])
m = M(notas)
r1 = m.correr()
ver("la primera corrida carga 17 y 18 y deja el resto a la segunda", r1 == (0, True) and [a for a, _ in m.salieron] == ["17:00", "18:00"])
r2 = m.correr()
ver("la segunda carga 19 y 20 sin repetir", r2 == (0, False) and [b for _, b in m.salieron] == ["16:48", "17:48", "18:48", "19:48"])
ver("otra corrida más no carga nada", m.correr() == (0, False) and len(m.salieron) == 4)

m = M(notas)
m.alpasar = lambda s: s.t.hour == 17 and s.dep.__setitem__(N.PAQUETE, SIN_18)
m.correr()
m.correr()
ver("sacar una del paquete la cancela en marcha", [a for a, _ in m.salieron] == ["17:00", "19:00", "20:00"])

m = M(notas[:1])
m.alpasar = lambda s: s.t.hour == 15 and s.dep.__setitem__(N.PAQUETE, DOS)
m.correr()
ver("sumar una con la corrida en marcha también sale", [a for a, _ in m.salieron] == ["17:00", "18:00"])

m = M(notas[:1])
m.alpasar = lambda s: setattr(s, "cortes", 3) if s.t.strftime("%H:%M") == "16:45" else None
m.correr()
ver("un corte de GitHub justo antes no la frena", m.salieron == [("17:00", "16:48")])

m = M(notas[:2], "16:50")
fallas = []


def falla(n):
    fallas.append(n["sale"][-5:])
    if len(fallas) < 2:
        raise N.requests.ConnectionError("x")
    return m.hacer(n)


ver("si falla la red, reintenta y sale", m.correr(falla) == (0, False) and [a for a, _ in m.salieron] == ["17:00", "18:00"])
m = M(notas[:2], "16:50")
ver("si una falla del todo, avisa y siguen las demás", m.correr(lambda n: {"estado": ""} if n["sale"].endswith("17:00") else m.hacer(n)) == (1, False)
    and [a for a, _ in m.salieron] == ["18:00"])
m = M(notas[:1], "19:00")
ver("una muy vencida no sale tarde", m.correr() == (1, False) and not m.salieron)

try:
    paquete(notas, autorizado=False)
    ver("sin autorización no se arma el paquete", False)
except SystemExit:
    ver("sin autorización no se arma el paquete", True)
guardado = {}
C.gh = lambda *a: guardado.__setitem__("b", Path(a[3]).read_bytes()) or ""
N.dejar(N.PAQUETE, paquete(notas))
ver("el paquete subido no deja leer ni el tema", b"tema-reservado" not in guardado["b"] and b"plan.json" not in guardado["b"])
ver("y se abre con la clave", N._cofre().decrypt(guardado["b"])[:2] == b"PK")
print(f"--- {bien}/{bien + mal} ---")
raise SystemExit(1 if mal else 0)
