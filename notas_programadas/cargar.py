"""Carga programada de notas por el ingreso editorial del diario (2/1/2027).

Cada nota es una carpeta con `nota.txt` y de 1 a 8 fotos, videos o audios (salen en orden de nombre: 01, 02…).
`plan.json` dice cuándo sale cada una:

    {"autorizado": true,
     "notas": [{"carpeta": "1-nombre", "sale": "2027-01-03 09:00", "lugar": "Chivilcoy", "habla": ""}]}

    python cargar.py --revisar     mira el plan y los archivos; no manda nada
    python cargar.py --conexion    prueba clave y bajada de fotos con un envío que el ingreso RECHAZA (no deposita)
    python cargar.py --reloj       espera y carga cada nota a su hora (la computadora tiene que seguir prendida)

Cada nota se carga ANTES minutos antes de la hora: la nube revisa cada
10 minutos y la arma en 1 a 3. Lo que manda el editor sale DIRECTO, sin los 10 minutos de freno (editor_wa.freno).
El mismo envío siempre lleva el mismo id, y lo ya cargado queda en `recibos.json`: volver a correrlo no duplica.
Las fotos van un rato al mismo depósito público de GitHub que usa el publicador, y se borran al terminar.
La clave se lee de la variable EDITORIAL_MCP_TOKEN; nunca se muestra.
Para que salgan con la computadora apagada, ver `nube.py`.
"""
import argparse
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

try:                              # en Windows, para los certificados del antivirus; en la nube no hace falta
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass
import requests  # noqa: E402

AQUI = Path(__file__).resolve().parent
URL = "https://editorial-mcp-neon.vercel.app/mcp"
REPO, TAG = "dlcchivilcoy/social_publisher", "img-latest"
ANTES = 12                       # minutos
TOPE = 30 * 1024 * 1024
TARDE = 90                       # si se pasó por más de esto, no se carga sola: se avisa
VISUAL = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm"}
AUDIO = {".mp3", ".m4a", ".ogg", ".wav"}


def decir(*a):
    print(datetime.now().strftime("%d/%m %H:%M:%S"), *a, flush=True)


def clave() -> str:
    if os.environ.get("EDITORIAL_MCP_TOKEN"):
        return os.environ["EDITORIAL_MCP_TOKEN"].strip()
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        return winreg.QueryValueEx(k, "EDITORIAL_MCP_TOKEN")[0]


def llamar(nombre: str, argumentos: dict) -> dict:
    r = requests.post(URL, timeout=290, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                              "params": {"name": nombre, "arguments": argumentos}},
                      headers={"Authorization": "Bearer " + clave(), "Accept": "application/json, text/event-stream"})
    r.raise_for_status()
    d = r.json()
    if "error" in d:
        raise RuntimeError(d["error"].get("message", "error"))
    res = d["result"]
    return {"texto": res["content"][0]["text"], "error": bool(res.get("isError")), **(res.get("structuredContent") or {})}


def leer(nota: dict) -> dict:
    """La nota con su texto y sus archivos. Lanza ValueError con lo que falta."""
    c = AQUI / nota["carpeta"]
    if not (c / "nota.txt").exists():
        raise ValueError(f"{nota['carpeta']}: falta nota.txt")
    texto = (c / "nota.txt").read_text(encoding="utf-8-sig").strip()
    sobra = [p.name for p in c.iterdir() if p.is_file() and p.name != "nota.txt" and p.suffix.lower() not in VISUAL | AUDIO]
    archivos = sorted(p for p in c.iterdir() if p.suffix.lower() in VISUAL | AUDIO)
    if len(texto) < 80:
        raise ValueError(f"{nota['carpeta']}: el texto está vacío o es muy corto")
    if len(texto) > 30000:
        raise ValueError(f"{nota['carpeta']}: el texto es demasiado largo")
    if sobra:
        raise ValueError(f"{nota['carpeta']}: archivos que el ingreso no acepta: {', '.join(sobra)}")
    if not 1 <= len(archivos) <= 8 or not any(p.suffix.lower() in VISUAL for p in archivos):
        raise ValueError(f"{nota['carpeta']}: van de 1 a 8 archivos y al menos una foto o un video")
    if any(p.suffix.lower() in AUDIO for p in archivos) and not nota.get("habla"):
        raise ValueError(f"{nota['carpeta']}: hay un audio y falta quién habla")
    peso = sum(p.stat().st_size for p in archivos)
    if peso > TOPE:
        raise ValueError(f"{nota['carpeta']}: pesa {peso / 1048576:.0f} MB y el tope es 30")
    return {"texto": texto, "archivos": archivos, "peso": peso,
            "sale": datetime.strptime(nota["sale"], "%Y-%m-%d %H:%M"), **{k: nota.get(k, "") for k in ("lugar", "habla")}}


def gh(*a) -> str:
    return subprocess.run(["gh", *a, "--repo", REPO], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def alojar(p: Path) -> tuple[str, str, str]:
    """(nombre en el depósito, enlace, huella del archivo)."""
    huella = hashlib.sha256(p.read_bytes()).hexdigest()
    nombre = f"ingreso_{huella[:16]}_{os.urandom(3).hex()}{p.suffix.lower()}"
    with tempfile.TemporaryDirectory() as t:
        copia = Path(t) / nombre
        shutil.copyfile(p, copia)
        gh("release", "upload", TAG, str(copia))
    return nombre, f"https://github.com/{REPO}/releases/download/{TAG}/{nombre}", huella


def cargar(nota: dict, enviar=llamar, subir=alojar, borrar=None) -> dict:
    borrar = borrar or (lambda n: gh("release", "delete-asset", TAG, n, "--yes"))
    d, subidos = leer(nota), []
    try:
        adjuntos = []
        for p in d["archivos"]:
            nombre, url, huella = subir(p)
            subidos.append(nombre)
            adjuntos.append({"download_url": url, "file_id": huella, "file_name": p.name})
        r = enviar("enviar_material", {"texto": d["texto"], "archivos": adjuntos, "autorizacion": True,
                                       "lugar": d["lugar"], "habla": d["habla"]})
        for _ in range(6):
            if r.get("estado") != "processing" or not r.get("id"):
                break
            time.sleep(20)
            r = enviar("consultar_envio", {"id": r["id"]})
        return r
    finally:
        for n in subidos:
            try:
                borrar(n)
            except Exception:  # noqa: BLE001 — el depósito se limpia solo a los 3 días
                decir("no pude borrar la copia temporal", n)


def recibos() -> dict:
    f = AQUI / "recibos.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def anotar(carpeta: str, r: dict) -> None:
    todos = recibos()
    todos[carpeta] = {"cuando": datetime.now().isoformat(timespec="seconds"), "id": r.get("id", ""),
                      "estado": r.get("estado", ""), "detalle": r.get("texto", "")[:300]}
    (AQUI / "recibos.json").write_text(json.dumps(todos, ensure_ascii=False, indent=2), encoding="utf-8")


def plan() -> dict:
    p = json.loads((AQUI / "plan.json").read_text(encoding="utf-8-sig"))
    nombres = [n["carpeta"] for n in p["notas"]]
    if len(set(nombres)) != len(nombres):
        raise ValueError("hay una carpeta repetida en el plan")
    return p


def revisar() -> bool:
    bien, hechos = True, recibos()
    for n in sorted(plan()["notas"], key=lambda x: x["sale"]):
        try:
            d = leer(n)
            ya = " · YA CARGADA" if hechos.get(n["carpeta"], {}).get("estado") == "received" else ""
            decir(f"{n['sale']}  {n['carpeta']}: {len(d['texto'])} letras, {len(d['archivos'])} archivo(s), "
                  f"{d['peso'] / 1048576:.1f} MB{ya}")
        except ValueError as e:
            bien = False
            decir("FALTA ALGO —", e)
    return bien


def conexion() -> bool:
    """Una foto que ya está en el depósito y, después, un archivo que no es foto: el ingreso baja la primera,
    rechaza el segundo y corta ANTES de depositar."""
    fotos = json.loads(gh("release", "view", TAG, "--json", "assets"))["assets"]
    foto = next(a for a in reversed(fotos) if a["name"].lower().endswith((".jpg", ".jpeg", ".png")))
    r = llamar("enviar_material", {"texto": "Prueba de conexión: no depositar.", "autorizacion": True, "archivos": [
        {"download_url": foto["url"], "file_id": "prueba-1", "file_name": "foto"},
        {"download_url": f"https://github.com/{REPO}/raw/main/CORRESPONSALES.md", "file_id": "prueba-2",
         "file_name": "prueba-no-es-foto"}]})
    decir("respuesta:", r["texto"])
    return r["error"] and "prueba-no-es-foto" in r["texto"]


def sigue(n: dict) -> bool:
    """¿La nota sigue en el plan, a la misma hora y autorizada? Sacarla de plan.json la cancela hasta último momento."""
    p = plan()
    return p.get("autorizado") is True and n in p["notas"]


def reloj(ahora=datetime.now, dormir=time.sleep, hacer=cargar, solo="") -> int:
    p = plan()
    if solo:
        p["notas"] = [n for n in p["notas"] if n["carpeta"] == solo]
        if not p["notas"]:
            decir(solo, "no está en el plan")
            return 2
    if p.get("autorizado") is not True:
        decir("El plan no está autorizado: no se carga nada.")
        return 2
    if not revisar():
        return 2
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)      # que la computadora no se duerma mientras espera
    mal = 0
    for n in sorted(p["notas"], key=lambda x: x["sale"]):
        previo = recibos().get(n["carpeta"], {}).get("estado")
        if previo in ("received", "processing"):
            decir(n["carpeta"], "ya se había mandado; no se repite")
            continue
        sale = datetime.strptime(n["sale"], "%Y-%m-%d %H:%M")
        while ahora() < sale - timedelta(minutes=ANTES):
            if not sigue(n):
                break
            dormir(20)
        if not sigue(n):
            decir(n["carpeta"], "se sacó del plan; no se carga")
            continue
        if ahora() > sale + timedelta(minutes=TARDE):
            mal += 1
            decir(n["carpeta"], "se pasó la hora; no se carga sola")
            continue
        try:
            r = hacer(n)
        except Exception as e:  # noqa: BLE001 — una nota que falla no frena a las demás
            # Sin respuesta clara puede haber entrado: queda «processing» para no mandarla dos veces.
            r = {"estado": "processing" if isinstance(e, requests.RequestException) else "failed",
                 "texto": f"{type(e).__name__}: {str(e)[:200]}"}
        anotar(n["carpeta"], r)
        if r.get("estado") != "received":
            mal += 1
        decir(n["carpeta"], "→", r.get("estado") or "rechazada", "|", r.get("texto", "").replace("\n", " ")[:250])
    return 1 if mal else 0


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--revisar", action="store_true")
    a.add_argument("--conexion", action="store_true")
    a.add_argument("--reloj", action="store_true")
    a.add_argument("--solo", default="", help="con --reloj: una sola carpeta")
    o = a.parse_args()
    if o.conexion:
        sys.exit(0 if conexion() else 1)
    if o.reloj:
        sys.exit(reloj(solo=o.solo))
    sys.exit(0 if revisar() else 1)
