# -*- coding: utf-8 -*-
"""La PREGUNTA FINAL para que la gente comente (28/11/2026, pedido del editor tras el informe de métricas: los videos
propios son lo que más comentarios trae; una pregunta concreta al final de los videos propios y de las notas
locales invita a contestar).

`pregunta(titulo, texto)` → una pregunta corta del tema, escrita por Gemini SOLO con lo que dice la nota (sin cifras
ni datos nuevos). En un fallecimiento, una víctima o un hecho trágico no va ninguna (""), y si Gemini no contesta
tampoco: mejor sin pregunta que una genérica fuera de lugar.

`agregar(caption, titulo, texto)` la pone como «💬 …» ANTES de los hashtags (Instagram recorta lo que va después de
los primeros 5) o al final. PREGUNTA_FINAL=0 lo apaga.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache

from utils.config import get

logger = logging.getLogger(__name__)

_PROMPT = """Sos editor de redes de Diario La Campaña y Radio del Centro (Chivilcoy, provincia de Buenos Aires).
Escribí UNA pregunta para el final del posteo de esta nota, que invite a los vecinos a comentar.

REGLAS:
- Concreta y del tema de la nota; que se conteste con la experiencia propia o la opinión del vecino
  («¿Cómo está la calle en tu barrio?», «¿Fuiste alguna vez a la fiesta?»). Nada genérico tipo «¿Qué opinás?».
- Máximo 90 caracteres, con signos de pregunta de apertura y cierre. Español rioplatense, tuteo con «vos».
- SIN cifras, sin datos que no estén en la nota, sin emojis, sin hashtags, sin juzgar a nadie, sin morbo.
- Si la nota trata de un fallecimiento, una víctima, un accidente con heridos, un delito contra una persona o algo
  triste, respondé exactamente: NADA
Respondé SOLO la pregunta (o NADA)."""


def activa() -> bool:
    return str(get("PREGUNTA_FINAL") or "1").strip().lower() not in ("0", "false", "no", "off")


@lru_cache(maxsize=256)
def _pedir(titulo: str, texto: str) -> str:
    from utils import gemini as G
    key = G._clave_por_defecto()
    model = get("GEMINI_MODEL") or G._MODELO_DEFAULT
    prompt = f"{_PROMPT}\n\nTÍTULO: {titulo}\n\nNOTA:\n{texto[:3500]}"
    r = G._generate(model, {"contents": [{"parts": [{"text": prompt}]}]}, key, timeout=90,
                    key_pool=G._gemini_keys(key))
    out = ""
    for part in (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts", []):
        out += part.get("text", "")
    return " ".join(out.split()).strip().strip('"').strip("«»").strip()


def limpia(p: str) -> str:
    """La pregunta controlada, o "" si no sirve (NADA, sin «?», con cifras, larga o con emojis)."""
    p = (p or "").strip()
    if not p or p.upper().startswith("NADA"):
        return ""
    if re.search(r"\d", p) or "#" in p or len(p) > 110 or not p.endswith("?"):
        return ""
    if re.search(r"[\U0001F300-\U0001FAFF]", p):
        return ""
    return p if p.startswith("¿") else "¿" + p.lstrip("¿")


def pregunta(titulo: str, texto: str = "") -> str:
    if not activa() or not (titulo or "").strip():
        return ""
    try:
        return limpia(_pedir((titulo or "").strip(), " ".join((texto or "").split())))
    except Exception as e:  # noqa: BLE001 — sin pregunta, el posteo sale igual
        logger.warning(f"Pregunta final: Gemini no contestó ({e}); sale sin pregunta.")
        return ""


def agregar(caption: str, titulo: str, texto: str = "", pregunta_fn=None) -> str:
    """El texto con «💬 ¿…?» antes del primer párrafo de hashtags (o al final). Si no hay pregunta, igual que antes."""
    if not caption or "💬" in caption:
        return caption
    p = (pregunta_fn or pregunta)(titulo, texto)
    if not p:
        return caption
    linea = f"💬 {p}"
    renglones = caption.split("\n")
    for i, r in enumerate(renglones):                 # antes del primer renglón de hashtags
        if r.strip().startswith("#"):
            antes = "\n".join(renglones[:i]).rstrip()
            return (antes + "\n\n" if antes else "") + linea + "\n\n" + "\n".join(renglones[i:]).lstrip()
    return caption.rstrip() + "\n\n" + linea
