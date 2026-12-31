"""Instagram y Facebook para los reels de entrevistas: reel e historia en cada una.

Es el mismo camino que usaba la PC de la radio (`dlc-video-pipeline`, `publish/meta.py`), sin
ubicación, colaborador ni caída al video clásico. El token va SIEMPRE en el encabezado, nunca en
la dirección: este repositorio y sus registros son públicos.
"""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import requests

from utils.config import get

GRAPH = "https://graph.facebook.com/v21.0"
CUENTA = "diarioyradio"
ESPERAS = (10, 30, 60)


class MetaError(RuntimeError):
    pass


def _cab(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _ig() -> tuple[str, str]:
    return _par("INSTAGRAM_USER_ID", "INSTAGRAM_ACCESS_TOKEN")


def _fb() -> tuple[str, str]:
    return _par("FACEBOOK_PAGE_ID", "FACEBOOK_PAGE_ACCESS_TOKEN")


def _par(a: str, b: str) -> tuple[str, str]:
    x, y = (get(a) or "").strip(), (get(b) or "").strip()
    if not x or not y:
        raise MetaError(f"faltan {a} / {b}")
    return x, y


def _check(r, paso: str) -> None:
    if r.status_code >= 400:
        raise MetaError(f"{paso}: {r.status_code} {r.text[:250]}")


def verificar_cuentas() -> None:
    """Antes de publicar: las dos cuentas tienen que ser @diarioyradio."""
    for red, (quien, token) in (("Instagram", _ig()), ("Facebook", _fb())):
        r = requests.get(f"{GRAPH}/{quien}", params={"fields": "username"},
                         headers=_cab(token), timeout=60)
        _check(r, f"{red}: verificar la cuenta")
        usuario = str(r.json().get("username") or "")
        if usuario.lower() != CUENTA:
            raise MetaError(f"{red}: la cuenta es «{usuario}» y no @{CUENTA}; no se publica nada")


# ------------------------------------------------------------------------------- Instagram
def _pasajero(r) -> bool:
    if r.status_code in (429, 500, 502, 503, 504):
        return True
    try:
        return bool((r.json().get("error") or {}).get("is_transient"))
    except ValueError:
        return False


def _ig_contenedor(user: str, token: str, datos: dict, que: str) -> str:
    """Crea el contenedor y espera a que Instagram procese el video. Hasta acá no salió nada al
    aire, así que se puede repetir entero sin riesgo de duplicar."""
    ultimo = ""
    for intento in range(3):
        if intento:
            time.sleep(ESPERAS[intento - 1])
        r = requests.post(f"{GRAPH}/{user}/media", headers=_cab(token), data=datos, timeout=120)
        if not r.ok:
            if _pasajero(r) or "2207003" in r.text:
                ultimo = f"{r.status_code} {r.text[:200]}"
                continue
            _check(r, f"IG crear contenedor ({que})")
        creado = r.json()["id"]
        limite = time.time() + 600
        while time.time() < limite:
            e = requests.get(f"{GRAPH}/{creado}", params={"fields": "status_code,status"},
                             headers=_cab(token), timeout=60)
            d = e.json() if e.ok else {}
            if d.get("status_code") == "FINISHED":
                return creado
            if d.get("status_code") in ("ERROR", "EXPIRED"):
                ultimo = str(d.get("status") or d["status_code"])
                break
            time.sleep(5)
        else:
            raise MetaError(f"IG: el video ({que}) no terminó de procesarse a tiempo")
    raise MetaError(f"IG: no se pudo preparar ({que}): {ultimo}")


def _ig_ya_salio(user: str, token: str, texto: str, desde: float, historia: bool) -> str:
    """Id del posteo si salió aunque Instagram haya contestado error (le pasó al bot el 01/09)."""
    r = requests.get(f"{GRAPH}/{user}/{'stories' if historia else 'media'}",
                     params={"fields": "id,caption,timestamp", "limit": 10},
                     headers=_cab(token), timeout=60)
    clave = " ".join(texto.split())[:80].lower()
    for m in (r.json().get("data") or []) if r.ok else []:
        try:
            cuando = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (KeyError, ValueError):
            continue
        # La historia no tiene texto: el único indicio es la hora.
        if cuando < desde - (5 if historia else 180):
            continue
        if historia or " ".join(str(m.get("caption") or "").split())[:80].lower() == clave:
            return str(m["id"])
    return ""


def _ig_publicar(user: str, token: str, creado: str, texto: str, que: str) -> dict:
    historia = que == "historia"
    desde = time.time()
    for intento in range(len(ESPERAS) + 1):
        if intento:
            time.sleep(ESPERAS[intento - 1])
            ya = _ig_ya_salio(user, token, texto, desde, historia)
            if ya:
                return _ig_salida(ya, token)
        r = requests.post(f"{GRAPH}/{user}/media_publish", headers=_cab(token),
                          data={"creation_id": creado}, timeout=120)
        if r.ok:
            return _ig_salida(str(r.json()["id"]), token)
        if not _pasajero(r):
            break
    time.sleep(ESPERAS[0])
    ya = _ig_ya_salio(user, token, texto, desde, historia)
    if ya:
        return _ig_salida(ya, token)
    raise MetaError(f"IG publicar {que}: {r.status_code} {r.text[:250]}")


def _ig_salida(media: str, token: str) -> dict:
    url = ""
    try:
        r = requests.get(f"{GRAPH}/{media}", params={"fields": "permalink"}, headers=_cab(token),
                         timeout=60)
        url = r.json().get("permalink", "") if r.ok else ""
    except (requests.RequestException, ValueError):
        pass
    return {"id": media, "url": url}


def ig_reel(video_url: str, texto: str, portada_url: str = "") -> dict:
    user, token = _ig()
    datos = {"media_type": "REELS", "video_url": video_url, "caption": texto[:2200],
             "share_to_feed": "true"}
    if portada_url:
        datos["cover_url"] = portada_url
    return _ig_publicar(user, token, _ig_contenedor(user, token, datos, "reel"), texto, "reel")


def ig_historia(video_url: str) -> dict:
    user, token = _ig()
    creado = _ig_contenedor(user, token, {"media_type": "STORIES", "video_url": video_url},
                            "historia")
    return _ig_publicar(user, token, creado, "", "historia")


# -------------------------------------------------------------------------------- Facebook
def _fb_subir(borde: str, video: Path, cierre: dict, que: str) -> tuple[str, dict]:
    pagina, token = _fb()
    base = f"{GRAPH}/{pagina}/{borde}"
    r = requests.post(base, headers=_cab(token), data={"upload_phase": "start"}, timeout=60)
    _check(r, f"FB {que}: start")
    d = r.json()
    video_id = str(d["video_id"])
    destino = d.get("upload_url") or f"https://rupload.facebook.com/video-upload/v21.0/{video_id}"
    r = requests.post(destino, data=video.read_bytes(), timeout=600,
                      headers={"Authorization": f"OAuth {token}", "offset": "0",
                               "file_size": str(video.stat().st_size)})
    _check(r, f"FB {que}: subir el video")
    r = requests.post(base, headers=_cab(token), timeout=120,
                      data={"upload_phase": "finish", "video_id": video_id, **cierre})
    _check(r, f"FB {que}: finish")
    try:
        fin = r.json() or {}
    except ValueError:
        fin = {}
    if fin.get("success") is False:
        raise MetaError(f"FB {que}: no lo aceptó: {str(fin)[:200]}")
    return video_id, fin


def fb_reel(video: Path, texto: str, portada: Path | None = None) -> dict:
    video_id, _ = _fb_subir("video_reels", video,
                            {"video_state": "PUBLISHED", "description": texto[:2200]}, "reel")
    _, token = _fb()
    for _ in range(24):                  # «finish» contesta enseguida y lo procesa después
        time.sleep(10)
        r = requests.get(f"{GRAPH}/{video_id}", params={"fields": "status"}, headers=_cab(token),
                         timeout=60)
        if not r.ok:
            continue
        estado = r.json().get("status") or {}
        video_st = str(estado.get("video_status") or "").lower()
        fase = str((estado.get("publishing_phase") or {}).get("status") or "").lower()
        if video_st in ("ready", "published") or fase == "complete":
            break
        if video_st in ("error", "expired") or fase in ("error", "failed"):
            raise MetaError(f"FB: el reel falló en el procesamiento ({str(estado)[:200]})")
    else:
        raise MetaError("FB: el reel no terminó de publicarse a tiempo (puede haber salido igual)")
    if portada:
        try:
            with portada.open("rb") as fh:
                r = requests.post(f"{GRAPH}/{video_id}/thumbnails", headers=_cab(token),
                                  data={"is_preferred": "true"}, timeout=180,
                                  files={"source": (portada.name, fh, "image/jpeg")})
            if not r.ok:
                print(f"FB: no se pudo poner la portada ({r.status_code})")
        except requests.RequestException as e:      # la tapa no tira abajo el video
            print(f"FB: falló la portada: {type(e).__name__}")
    return {"id": video_id, "url": f"https://www.facebook.com/reel/{video_id}"}


def fb_historia(video: Path) -> dict:
    video_id, fin = _fb_subir("video_stories", video, {}, "historia")
    return {"id": str(fin.get("post_id") or video_id), "url": ""}
