"""La cola: un archivo por reel en `state/redes_entrevistas/`, y uno por hora sale al aire.

Los archivos los escribe la PC de la radio y los actualiza esto, los dos por la API de GitHub con
el `sha` del que leyeron: si el otro lo cambió en el medio, la escritura se rechaza. Así una
corrección nunca pisa a un reel que se está publicando, ni al revés.
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from . import meta

REPO = os.environ.get("GITHUB_REPOSITORY") or "dlcchivilcoy/social_publisher"
API = "https://api.github.com"
CARPETA = "state/redes_entrevistas"
TAG = "redes-entrevistas"
ZONA = ZoneInfo("America/Argentina/Buenos_Aires")
REDES = ("instagram", "facebook", "instagram_story", "facebook_story")
SEPARACION = timedelta(minutes=30)
CORTADA = timedelta(minutes=70)          # el paso dura menos: si sigue «publicando», se cortó
FALLAS_VIDEO = 6
GUARDAR = timedelta(days=5)


class Cambio(Exception):
    """El archivo cambió desde que se leyó."""


def _cab() -> dict:
    return {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json"}


def leer() -> dict:
    """{id: (documento, sha)} con lo que hay ahora en el repositorio, en una sola consulta."""
    dueno, nombre = REPO.split("/")
    q = ("query($d:String!,$n:String!,$e:String!){repository(owner:$d,name:$n){object(expression:$e)"
         "{... on Tree{entries{name oid object{... on Blob{text}}}}}}}")
    r = requests.post(f"{API}/graphql", headers=_cab(), timeout=60, json={
        "query": q, "variables": {"d": dueno, "n": nombre, "e": f"main:{CARPETA}"}})
    r.raise_for_status()
    cuerpo = r.json()
    if cuerpo.get("errors"):
        raise RuntimeError(f"GitHub: {str(cuerpo['errors'])[:200]}")
    arbol = cuerpo["data"]["repository"]["object"] or {}
    return {e["name"][:-5]: (json.loads(e["object"]["text"]), e["oid"])
            for e in arbol.get("entries") or [] if e["name"].endswith(".json")}


def guardar(doc: dict, sha: str) -> str:
    r = requests.put(f"{API}/repos/{REPO}/contents/{CARPETA}/{doc['id']}.json", headers=_cab(),
                     timeout=60, json={
        "message": f"Reel {doc['id']}: {doc['estado']} [skip ci]", "branch": "main", "sha": sha,
        "content": base64.b64encode(json.dumps(doc, ensure_ascii=False, indent=1)
                                    .encode("utf-8")).decode("ascii")})
    if r.status_code in (409, 422):
        raise Cambio(doc["id"])
    r.raise_for_status()
    return r.json()["content"]["sha"]


def anotar(doc: dict, sha: str) -> str:
    """Guarda un resultado. Nadie más toca un archivo «publicando», así que un rechazo es otro
    commit que entró a la vez en el repositorio: se insiste."""
    for i in range(6):
        try:
            return guardar(doc, sha)
        except (Cambio, requests.RequestException):
            if i == 5:
                raise
            time.sleep(5 * (i + 1))
            sha = leer().get(doc["id"], (None, sha))[1]
    return sha


def disparar(workflow: str) -> None:
    r = requests.post(f"{API}/repos/{REPO}/actions/workflows/{workflow}/dispatches",
                      headers=_cab(), json={"ref": "main"}, timeout=60)
    r.raise_for_status()


def avisar_a_x_y_tiktok() -> None:
    """El reel ya tomó su turno: el distribuidor suelta su recorte para X y TikTok (Buffer). Si falla,
    lo suelta igual en su próxima pasada, de día cada 20 minutos."""
    try:
        disparar("distribuidor.yml")
    except requests.RequestException as e:
        print(f"no se pudo avisar al distribuidor: {type(e).__name__}")


def fecha(texto) -> datetime | None:
    try:
        return datetime.fromisoformat(str(texto))
    except ValueError:
        return None


def hora_de(ahora: datetime) -> datetime:
    return ahora.astimezone(ZONA).replace(minute=0, second=0, microsecond=0)


def situacion(docs: list[dict], ahora: datetime) -> dict:
    """Qué reel toca ahora y, si a ninguno, cuándo es el próximo turno (None: cola vacía)."""
    cola = sorted((d for d in docs if d["estado"] == "pendiente"),
                  key=lambda d: (d["job"], d["pieza"]))
    if not cola:
        return {"listos": [], "proximo": None}
    tomadas = [t for t in (fecha(d.get("tomada")) for d in docs) if t]
    ultima = max(tomadas) if tomadas else None
    proximo = min(fecha(d["desde"]) for d in cola)
    if ultima:
        proximo = max(proximo, hora_de(ultima) + timedelta(hours=1), ultima + SEPARACION)
    if ahora < proximo:
        return {"listos": [], "proximo": proximo}
    return {"listos": [d for d in cola if fecha(d["desde"]) <= ahora], "proximo": ahora}


def _se_baja(url: str) -> bool:
    for i in range(4):
        if i:
            time.sleep(5 * i)
        try:
            if requests.head(url, allow_redirects=True, timeout=60).status_code == 200:
                return True
        except requests.RequestException:
            pass
    return False


def _bajar(url: str, destino: Path) -> Path:
    r = requests.get(url, timeout=300)
    r.raise_for_status()
    destino.write_bytes(r.content)
    return destino


def _limpio(e: Exception) -> str:
    return re.sub(r"\?[^\s'\"]*", "", str(e))[:300] or type(e).__name__


def _publicar_en(red: str, doc: dict, tmp: Path) -> dict:
    texto = (doc.get("textos") or {}).get(red, "")
    if red == "instagram":
        return meta.ig_reel(doc["video"], texto, doc.get("portada") or "")
    if red == "instagram_story":
        return meta.ig_historia(doc["video_historia"])
    if red == "facebook":
        portada = _bajar(doc["portada"], tmp / "tapa.jpg") if doc.get("portada") else None
        return meta.fb_reel(_bajar(doc["video"], tmp / "reel.mp4"), texto, portada)
    return meta.fb_historia(_bajar(doc["video_historia"], tmp / "historia.mp4"))


def _cerrar_cortadas(docs: dict, ahora: datetime) -> None:
    for doc, sha in list(docs.values()):
        tomada = fecha(doc.get("tomada"))
        if doc["estado"] != "publicando" or (tomada and ahora - tomada < CORTADA):
            continue
        for r in doc["redes"].values():
            if r["estado"] == "publicando":
                r.update(estado="error",
                         error="se cortó mientras se publicaba: puede haber salido igual")
        quedan = any(r["estado"] == "pendiente" for r in doc["redes"].values())
        doc["estado"] = "pendiente" if quedan else "terminada"
        docs[doc["id"]] = (doc, anotar(doc, sha))


def pasada(ahora: datetime | None = None) -> dict:
    """Publica el reel de esta hora, si toca. Devuelve qué hizo y cuándo es el próximo turno."""
    ahora = ahora or datetime.now(ZONA)
    docs = leer()
    _cerrar_cortadas(docs, ahora)
    s = situacion([d for d, _ in docs.values()], ahora)
    if not s["listos"]:
        return {"accion": "nada", "proximo": s["proximo"]}
    meta.verificar_cuentas()

    for doc in s["listos"]:
        sha = docs[doc["id"]][1]
        if not all(_se_baja(doc[k]) for k in ("video", "video_historia", "portada") if doc.get(k)):
            # A las redes todavía no les llegó nada: se prueba en la próxima pasada, y mientras
            # tanto el turno lo usa el reel que sigue.
            doc["fallas_video"] = int(doc.get("fallas_video") or 0) + 1
            if doc["fallas_video"] >= FALLAS_VIDEO:
                doc["estado"] = "terminada"
                for r in doc["redes"].values():
                    if r["estado"] == "pendiente":
                        r.update(estado="error", error="no se pudo hospedar: GitHub no entrega "
                                                       "el archivo")
            try:
                guardar(doc, sha)
            except Cambio:
                pass
            print(f"{doc['id']}: GitHub no entrega el archivo; se sigue con otro")
            continue
        doc.update(estado="publicando", tomada=ahora.isoformat(timespec="seconds"))
        faltan = [r for r in REDES if (doc["redes"].get(r) or {}).get("estado") == "pendiente"]
        if faltan:
            doc["redes"][faltan[0]]["estado"] = "publicando"
        try:
            sha = guardar(doc, sha)
        except Cambio:
            print(f"{doc['id']}: cambió recién; se vuelve a mirar en la próxima pasada")
            return {"accion": "cambio", "proximo": ahora + timedelta(minutes=2)}
        avisar_a_x_y_tiktok()
        with tempfile.TemporaryDirectory() as tmp:
            for i, red in enumerate(faltan):
                try:
                    res = _publicar_en(red, doc, Path(tmp))
                    doc["redes"][red].update(estado="publicada", id=str(res["id"]),
                                             url=res.get("url") or "", error="")
                except Exception as e:                  # noqa: BLE001 - una red no frena a otra
                    doc["redes"][red].update(estado="error", error=_limpio(e))
                print(f"{doc['id']} · {red}: {doc['redes'][red]['estado']} "
                      f"{doc['redes'][red].get('error') or ''}")
                if i + 1 < len(faltan):
                    doc["redes"][faltan[i + 1]]["estado"] = "publicando"
                else:
                    doc["estado"] = "terminada"
                sha = anotar(doc, sha)
        docs[doc["id"]] = (doc, sha)
        s = situacion([d for d, _ in docs.values()], ahora)
        return {"accion": "publicada", "id": doc["id"], "proximo": s["proximo"],
                "errores": [r for r in faltan if doc["redes"][r]["estado"] == "error"]}
    return {"accion": "sin_video", "proximo": ahora + timedelta(minutes=20)}


def limpiar(ahora: datetime | None = None) -> None:
    """Saca de la carpeta los reels cerrados hace días, y del Release los archivos sin uso."""
    ahora = ahora or datetime.now(ZONA)
    docs = leer()
    en_uso = set()
    for doc, sha in docs.values():
        if doc["estado"] in ("pendiente", "publicando"):
            en_uso |= {str(doc.get(k) or "").rsplit("/", 1)[-1]
                       for k in ("video", "video_historia", "portada")}
        elif ahora - (fecha(doc.get("tomada") or doc.get("encolada")) or ahora) > GUARDAR:
            requests.delete(f"{API}/repos/{REPO}/contents/{CARPETA}/{doc['id']}.json",
                            headers=_cab(), timeout=60,
                            json={"message": f"Reel {doc['id']}: archivado [skip ci]", "sha": sha,
                                  "branch": "main"})
    r = requests.get(f"{API}/repos/{REPO}/releases/tags/{TAG}", headers=_cab(), timeout=60)
    for a in (r.json().get("assets") or []) if r.ok else []:
        subido = fecha(str(a["created_at"]).replace("Z", "+00:00"))
        # Un día de margen: la PC sube primero el archivo y después lo anota.
        if a["name"] not in en_uso and subido and ahora - subido > timedelta(days=1):
            requests.delete(f"{API}/repos/{REPO}/releases/assets/{a['id']}", headers=_cab(),
                            timeout=60)
