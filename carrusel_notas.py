"""Carrusel de NOTAS (10:00).

INSTAGRAM, desde el 18/10/2026 (pedido del usuario: «meter todas las notas del carrusel de las 10 como
notas individuales, como carrusel explicativo, espaciadas cada 5 minutos»): cada nota sale SOLA, como
un carrusel EXPLICATIVO (la portada de la nota + 4 a 6 láminas que la cuentan, escritas por Gemini con
lo que dice la nota), una cada CARRUSEL_INTERVALO_MIN (5) minutos, en el orden del número del archivo.
El texto lleva el sitio, nunca el link de la nota. CARRUSEL_INDIVIDUAL=0 vuelve al carrusel único.

Facebook (si está en CARRUSEL_PLATFORMS) sigue con un solo posteo con TODAS las notas (un slide por
nota: foto + titular + resumen breve), ordenadas por el número con que empieza el
nombre del archivo. Además:
  - publica cada nota en Wix/web (destino del "seguí leyendo"),
  - comparte cada nota en X (Twitter) como tweet individual con link a la nota,
  - sube a las historias de IG la portada del carrusel (CARRUSEL_HISTORIA).
Reemplaza el feed por nota (07:00/13:00) y las historias por nota (07:15).
"""
import base64
import json
import os
import re
import smtplib
import ssl
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

from file_scanner import _normalize, _page_number, _pair_in_folder, find_todays_edition
from platforms import facebook, instagram, wix
from publisher import (_hashtags, _load_ledger, _prepare_image, _resumen,
                       _save_ledger)
from story_image import (compose_carrusel_slide, compose_carrusel_story, compose_lamina_carrusel, compose_tapa_slide,
                         es_horizontal, estilos_carrusel)
from utils.branding import linea_canal_yt, sitio_web
from utils.config import get
from utils.logger import get_logger

logger = get_logger("carrusel_notas")

# Ledger propio de la carga a la WEB (Wix), independiente de .publicado.json.
# La corrida de las 7:00 (--notes-web) sube las notas a Wix y las marca acá; el
# carrusel de las 10:00 NO vuelve a subir a Wix las que ya están marcadas (evita
# duplicar en la web), pero igual arma el carrusel/historia en FB/IG.
WEB_LEDGER_NAME = ".web.json"


def _load_web_ledger(posts_folder: Path) -> set[str]:
    path = posts_folder / WEB_LEDGER_NAME
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        logger.warning("No se pudo leer el registro de la web; se asume vacío.")
        return set()


def _save_web_ledger(posts_folder: Path, keys: set[str]) -> None:
    (posts_folder / WEB_LEDGER_NAME).write_text(
        json.dumps(sorted(keys), ensure_ascii=False, indent=2), encoding="utf-8")


# Ledger propio de X (Twitter): cada nota se tuitea UNA sola vez (independiente de
# Wix/FB/IG). Se persiste en state/ por el workflow para no duplicar entre corridas.
X_LEDGER_NAME = ".x.json"


def _load_x_ledger(posts_folder: Path) -> set[str]:
    path = posts_folder / X_LEDGER_NAME
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        logger.warning("No se pudo leer el registro de X; se asume vacío.")
        return set()


def _save_x_ledger(posts_folder: Path, keys: set[str]) -> None:
    (posts_folder / X_LEDGER_NAME).write_text(
        json.dumps(sorted(keys), ensure_ascii=False, indent=2), encoding="utf-8")


# Ledger propio de los posteos INDIVIDUALES a Facebook (un posteo por nota). Es su
# propio eje (independiente de la web/carrusel): así, si una nota se subió a la web
# pero su posteo de FB falló, se reintenta sin re-subir la web. Se persiste en state/.
FB_LEDGER_NAME = ".fb.json"


def _load_fb_ledger(posts_folder: Path) -> set[str]:
    path = posts_folder / FB_LEDGER_NAME
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        logger.warning("No se pudo leer el registro de Facebook; se asume vacío.")
        return set()


def _save_fb_ledger(posts_folder: Path, keys: set[str]) -> None:
    (posts_folder / FB_LEDGER_NAME).write_text(
        json.dumps(sorted(keys), ensure_ascii=False, indent=2), encoding="utf-8")


def _fb_individual_activo() -> bool:
    """Posteo individual de cada nota a Facebook (uno por nota). ON por defecto; se
    apaga con NOTAS_FB_INDIVIDUAL=0. Instagram sigue con el carrusel (no se toca)."""
    return str(get("NOTAS_FB_INDIVIDUAL") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _fb_intervalo_seg() -> int:
    """Minutos entre una nota y la siguiente en Facebook (NOTAS_FB_INTERVALO_MIN). 15 desde el 20/10/2026
    (pedido del editor: «que se publiquen desde las 7am de lunes a viernes pero cada 15 minutos»); antes
    salían cada 2 minutos (POST_DELAY_SECONDS)."""
    try:
        return max(0, int(float(get("NOTAS_FB_INTERVALO_MIN") or 20) * 60))
    except ValueError:
        return 1200


TZ_AR = timezone(timedelta(hours=-3))
# 25/11/2026 (el editor: «en Facebook repartí las notas entre las 6 y las 12, unos 3 posteos cada 20 minutos»):
# una cada 20 min (NOTAS_FB_INTERVALO_MIN) y la última antes de las 11:40, no de las 12: GitHub corta una corrida a
# las 6 h y --notes-web arranca a las 6:00 (timeout del workflow 355 min). Antes, de 6 a 8 cada 15 min como mucho.
FB_HASTA_DEFECTO = "11:40"
FB_INTERVALO_MIN_SEG = 180


def _fb_hasta(ahora: datetime | None = None) -> datetime | None:
    """Hasta qué hora tienen que haber salido todas las notas en Facebook (NOTAS_FB_HASTA, «08:00»).
    18/11/2026, pedido del editor por el informe de métricas («en face … ponelos más temprano, de 6 a 8 am»:
    a las 6 rinden más del triple que el promedio). «0» lo apaga y vuelve al intervalo fijo."""
    crudo = str(get("NOTAS_FB_HASTA") or FB_HASTA_DEFECTO).strip()
    if crudo in ("0", ""):
        return None
    try:
        h, m = (int(x) for x in crudo.split(":"))
    except ValueError:
        return None
    ahora = ahora or datetime.now(TZ_AR)
    return ahora.replace(hour=h, minute=m, second=0, microsecond=0)


def _fb_intervalo_para(pendientes: int, ahora: datetime | None = None) -> int:
    """Segundos entre nota y nota: los de NOTAS_FB_INTERVALO_MIN, achicados para que la última salga antes
    de NOTAS_FB_HASTA (nunca menos de 3 minutos). Si ya pasó esa hora, el intervalo de siempre."""
    base = _fb_intervalo_seg()
    ahora = ahora or datetime.now(TZ_AR)
    hasta = _fb_hasta(ahora)
    if pendientes < 2 or hasta is None or hasta <= ahora:
        return base
    return min(base, max(FB_INTERVALO_MIN_SEG, int((hasta - ahora).total_seconds() // (pendientes - 1))))


# ── Posteo de cada nota en Facebook: SUBIENDO LA FOTO PROPIA (imagen garantizada) ─────
# No se puede confiar en que Facebook arme la tarjeta del link: cuando scrapea una nota
# de Wix RECIÉN publicada, el Open Graph todavía no está propagado para robots (tarda
# ~horas) y FB devuelve la MISMA foto para todas (og_object vacío). Por eso subimos la
# foto propia de la nota directamente (photo post) + el link en el texto: la imagen
# SIEMPRE es la correcta y el link queda clickeable. Kill-switch NOTAS_FB_FOTO=0 vuelve
# al posteo de solo-link (FB arma la tarjeta él mismo, con el problema de la foto).


def _fb_foto_activo() -> bool:
    """True (por defecto) → se sube la FOTO propia de la nota + link en el texto (imagen
    garantizada). NOTAS_FB_FOTO=0 → vuelve al posteo de SOLO el link (tarjeta de FB)."""
    return str(get("NOTAS_FB_FOTO") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _caption_fb_nota(volanta: str, titular: str, url: str) -> str:
    """Texto del posteo de foto en Facebook: TITULAR y LINK en los PRIMEROS renglones, para
    que se vean SIN tener que tocar «Ver más» (pedido 2026-08-28).

    Facebook corta el texto de un posteo con foto a los pocos renglones y **cuenta los
    renglones EN BLANCO como renglones**. Antes esto eran tres párrafos separados por líneas
    vacías: el link caía en el renglón 5 y quedaba siempre escondido. Ahora va compacto
    —volanta y titular en el MISMO renglón, link en el siguiente— y sin la muletilla «Leé la
    nota completa», que solo gastaba caracteres. De 5 renglones a 2.

    La URL igual es larga (~120 caracteres, porque Wix devuelve el dominio en punycode), así
    que en pantallas chicas la cola puede recortarse; lo que importa es que el titular y el
    link queden arriba y el enlace siga siendo clickeable. La FOTO se sube aparte."""
    from utils.branding import link_nota
    cabeza = f"📰 {volanta} — {titular}" if volanta else f"📰 {titular}"
    return f"{cabeza}\n👉 {link_nota(url)}"


# ── La PLACA de Instagram y más texto en Facebook (16/12/2026) ─────────────────────────
# El editor: «la foto quiero que sea la misma que se genera para Instagram, con la placa y texto; y que haya más
# texto en la descripción, no solo titular y link». La imagen es la portada del carrusel de Instagram (misma foto,
# volanta, titular y color), sin «01 / 05» ni «Deslizá», porque acá va sola. El titular y el link siguen en los
# dos primeros renglones (se ven sin «Ver más»); abajo, el resumen. Si la placa falla, sale la foto de la nota.
# NOTAS_FB_PLACA=0 vuelve a la foto sola; NOTAS_FB_TEXTO=0, a solo titular y link.
FB_TEXTO_DEFECTO = 650


def _fb_placa_activa() -> bool:
    return str(get("NOTAS_FB_PLACA") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _fb_texto_max() -> int:
    """Caracteres del resumen en Facebook (NOTAS_FB_TEXTO); 0 = sin resumen."""
    try:
        return max(0, int(get("NOTAS_FB_TEXTO") or FB_TEXTO_DEFECTO))
    except ValueError:
        return FB_TEXTO_DEFECTO


def portada_sin_placa(foto) -> bool:
    """¿La portada va con la imagen sola? Sí cuando la imagen YA ES un afiche (flyer, placa, invitación) vertical o
    cuadrado. Un afiche apaisado (16:9) lleva nuestra placa con el titular, como cualquier foto (pedido del usuario,
    16/12/2026). AFICHE_SIN_PLACA=0 lo apaga. A Gemini se le pregunta solo si la forma lo pide."""
    if (get("AFICHE_SIN_PLACA") or "1").strip().lower() in ("0", "no", "false", "off"):
        return False
    return not es_horizontal(foto) and _es_afiche(foto)


def _es_afiche(foto) -> bool:
    """gemini.es_placa_armada, una sola vez por imagen en la corrida."""
    clave = str(foto)
    if clave not in _AFICHES:
        from utils import gemini
        _AFICHES[clave] = gemini.es_placa_armada(foto)
    return _AFICHES[clave]


_AFICHES: dict = {}


def _placa_fb(note: dict, volanta: str, titular: str, cuerpo: list, k: int):
    """La portada de Instagram de esta nota, o None (va la foto sola). `k`: el lugar de la nota en la edición,
    el mismo que usa Instagram para intercalar los colores."""
    if not _fb_placa_activa():
        return None
    try:
        if portada_sin_placa(note["image"]):
            logger.info(f"[facebook] «{titular[:40]}»: la imagen es un afiche vertical o cuadrado, va sola")
            return None
        return compose_carrusel_slide(note["image"], volanta, _titular_placa_comun(volanta, titular, cuerpo),
                                      cuerpo[0] if cuerpo else "", site_url=_site(), tema=_tema_de(k),
                                      afiche=es_horizontal(note["image"]) and _es_afiche(note["image"]))
    except Exception as e:  # noqa: BLE001 — sin placa, la nota sale con su foto
        logger.warning(f"[facebook] no pude armar la placa de «{titular[:40]}» ({e}): sale con la foto sola")
        return None


def _caption_fb_largo(volanta: str, titular: str, url: str, cuerpo: list) -> str:
    """Titular y link arriba, como siempre, y debajo el resumen de la nota."""
    caption, tope = _caption_fb_nota(volanta, titular, url), _fb_texto_max()
    texto = "\n\n".join(cuerpo or [])
    if not tope or not texto.strip():
        return caption
    from utils import gemini

    def escribir(v, t, c, max_chars):
        return gemini.resumen_caption(v, t, c, max_chars=max_chars, red="Facebook", oraciones="Cuatro a seis",
                                      min_chars=round(max_chars * 0.6))
    resumen = _resumen_nota(volanta, titular, cuerpo, texto, max_chars=tope, escribir=escribir)
    oraciones = _oraciones(resumen)
    if len(resumen) > 300 and len(oraciones) >= 3:      # en dos párrafos, que en el celular se lee mejor
        medio = (len(oraciones) + 1) // 2
        resumen = " ".join(oraciones[:medio]) + "\n\n" + " ".join(oraciones[medio:])
    return caption + (f"\n\n{resumen}" if resumen else "")


# ── Las notas de Facebook en REEL (25/11/2026) ─────────────────────────────────────────
# El editor: «tratá de convertir los carruseles en reels». En Facebook el reel trae seguidores (cultura 3,4 por
# posteo, salud 2,4) y rinde el doble que la foto en casi todas las categorías; menos en POLICIALES y CLIMA, donde la
# foto rinde el triple (informe de métricas del 16 al 22/11): esas siguen en foto. El reel es el mismo que ya existía
# para Instagram (las placas del carrusel explicativo, sin numerar). Facebook acepta 30 reels por API cada 24 h y
# por página, y la página ya publica unos 29 (videos propios, entrevistados, reels de prueba): antes de cada reel se
# cuenta cuántos hay y, si no queda lugar (NOTAS_FB_REELS_TECHO, 27), la nota sale en foto. Si el reel falla,
# también sale en foto: ninguna nota se pierde. NOTAS_FB_REEL=0 vuelve todo a foto.
FB_REELS_TECHO_DEFECTO = 27
FB_REEL_EN_FOTO = ("policiales", "clima")


# 10/12/2026 (informe del 30/11 al 6/12: en Facebook las notas de la mañana en reel rindieron ~200 vistas contra
# 800 a 1.800 en foto, y los 5 peores posteos de la semana fueron esos reels): APAGADO, todas vuelven a FOTO con
# link. NOTAS_FB_REEL=1 vuelve el reel.
def _fb_reel_activo() -> bool:
    return str(get("NOTAS_FB_REEL") or "0").strip().lower() in ("1", "true", "si", "sí", "on")


def _fb_reels_techo() -> int:
    try:
        return int(get("NOTAS_FB_REELS_TECHO") or FB_REELS_TECHO_DEFECTO)
    except ValueError:
        return FB_REELS_TECHO_DEFECTO


def _fb_categoria(volanta: str, titular: str, cuerpo: list) -> str:
    """La categoría de la nota con el mismo criterio que usa el informe de métricas."""
    from metricas_redes.etiquetas import categoria_por_texto
    return categoria_por_texto(" ".join([volanta or "", titular or "", " ".join((cuerpo or [])[:2])]))


def _fb_va_en_reel(volanta: str, titular: str, cuerpo: list) -> bool:
    return _fb_reel_activo() and _fb_categoria(volanta, titular, cuerpo) not in FB_REEL_EN_FOTO


def _fb_reels_24h():
    """Reels de la página en las últimas 24 h (de cualquier corrida), o None si no se pudo leer."""
    import requests
    page_id, token = get("FACEBOOK_PAGE_ID"), get("FACEBOOK_PAGE_ACCESS_TOKEN")
    if not page_id or not token:
        return None
    desde = datetime.now(timezone.utc) - timedelta(hours=24)
    url = f"https://graph.facebook.com/{facebook.GRAPH_VERSION}/{page_id}/video_reels"
    params, total = {"fields": "created_time", "limit": 100, "access_token": token}, 0
    try:
        for _ in range(3):
            r = requests.get(url, params=params, timeout=30)
            if r.status_code >= 400:
                return None
            d = r.json() or {}
            viejos = False
            for x in d.get("data") or []:
                try:
                    cuando = datetime.strptime((x.get("created_time") or "")[:19], "%Y-%m-%dT%H:%M:%S")
                except ValueError:
                    continue
                if cuando.replace(tzinfo=timezone.utc) < desde:
                    viejos = True
                    continue
                total += 1
            siguiente = ((d.get("paging") or {}).get("next")) or ""
            if viejos or not siguiente:
                return total
            url, params = siguiente, None      # el «next» ya trae todo (también el token)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[facebook] no pude contar los reels de la página: {type(e).__name__}")
        return None
    return total


def _fb_hay_lugar_reel(contar=None) -> bool:
    n = (contar or _fb_reels_24h)()
    if n is None:
        logger.warning("[facebook] no sé cuántos reels tiene la página en 24 h: la nota sale en foto")
        return False
    if n >= _fb_reels_techo():
        logger.info(f"[facebook] la página ya tiene {n} reels en 24 h (techo {_fb_reels_techo()}): sale en foto")
        return False
    return True


def _con_pregunta(caption: str, titular: str, cuerpo) -> str:
    """28/11/2026: la pregunta para comentar al final del posteo de Facebook (utils/pregunta_final.py). El titular y
    el link siguen arriba; la pregunta va al final. Si no hay (nota triste o Gemini no contestó), igual que antes."""
    from utils import pregunta_final as PF
    return PF.agregar(caption, titular, " ".join(cuerpo or []))


def _caption_fb_reel(volanta: str, titular: str, url: str, primer: str) -> str:
    """El texto del reel: el mismo comienzo que la foto (titular y link arriba) y un resumen corto."""
    resumen = _resumen_caption(primer, 280) if primer else ""
    return _caption_fb_nota(volanta, titular, url) + (f"\n\n{resumen}" if resumen else "")


def _armar_reel_fb(note: dict, volanta: str, titular: str, cuerpo: list, primer: str, k: int) -> Path:
    placas = _carrusel_explicativo(note, volanta, titular, cuerpo, primer, _site(), tema=_tema_de(k),
                                   numerar=False)
    return _reel_de_placas(placas)


def _publicar_reel_fb(caption: str, mp4: Path) -> dict:
    """Solo como REEL (sin caer al video común, que en Facebook rinde menos de la mitad)."""
    return facebook._publish_reel(caption, mp4)


# ── Aviso: que ninguna nota de la carpeta se pierda en silencio ───────────────────────
# El objetivo es que se posteen TODAS las notas de la carpeta. Si alguna no se pudo
# (sin foto que coincida, sin link en la web, o error al postear), mandamos un mail para
# que no pase desapercibido.
def _enviar_mail(asunto: str, cuerpo: str) -> bool:
    """Mail de aviso al diario (best-effort, mismo patrón que el resto del publicador)."""
    remitente = get("MAIL_FROM")
    password = get("MAIL_APP_PASSWORD")
    destino = (get("VIDEOS_NOTIFY_EMAIL") or get("FARMACIAS_NOTIFY_EMAIL")
               or get("MAIL_FROM") or "").strip()
    if not remitente or not password or not destino:
        logger.warning("[facebook] sin credenciales de mail: no se manda el aviso de notas.")
        return False
    msg = EmailMessage()
    msg["From"] = formataddr((get("MAIL_FROM_NAME") or "Diario La Campaña", remitente))
    msg["To"] = destino
    msg["Subject"] = asunto
    msg.set_content(cuerpo)
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP(get("SMTP_HOST") or "smtp.gmail.com",
                          int(get("SMTP_PORT") or 587), timeout=60) as s:
            s.starttls(context=ctx)
            s.login(remitente, password)
            s.send_message(msg)
        logger.info(f"[facebook] aviso de notas no posteadas enviado a {destino}")
        return True
    except Exception as e:
        logger.error(f"[facebook] no se pudo enviar el aviso: {e}")
        return False


def _docx_sin_nota(posts_folder: Path, notes: list) -> list[str]:
    """Nombres de .docx que están en la edición de hoy pero NO quedaron emparejados con
    una foto (por eso, con el método de subir la foto, no se pueden postear). Sirve para
    avisar y que no se pierdan en silencio."""
    ed = find_todays_edition(posts_folder)
    if ed is None:
        return []
    emparejados = {n["docx"].name for n in notes}
    return sorted(p.stem for p in ed.rglob("*.docx")
                  if not p.name.startswith("~") and p.name not in emparejados)


def _avisar_notas_no_posteadas(sin_foto: list[str], sin_url: list[str], errores: list[str]) -> None:
    """Si alguna nota de la carpeta NO se pudo postear en Facebook, manda un mail para que
    no pase desapercibido (el objetivo es que se carguen TODAS)."""
    if not (sin_foto or sin_url or errores):
        return
    lineas = ["Algunas notas de hoy NO se postearon en Facebook:\n"]
    if sin_foto:
        lineas.append("• SIN FOTO que coincida (revisá que cada nota tenga su imagen con "
                      "nombre parecido, o el mismo número al inicio del archivo):")
        lineas += [f"   - {t}" for t in sin_foto]
    if sin_url:
        lineas.append("• No se encontró su link en la web (se reintenta la próxima corrida):")
        lineas += [f"   - {t}" for t in sin_url]
    if errores:
        lineas.append("• Error al postear:")
        lineas += [f"   - {t}" for t in errores]
    lineas.append("\n— Publicador Diario La Campaña")
    _enviar_mail("⚠️ Notas que NO salieron en Facebook", "\n".join(lineas))


def _postear_notas_facebook(posts_folder: Path, notes: list, dry_run: bool) -> None:
    """Postea cada nota del día en Facebook, una por una. Por defecto SUBE la foto propia
    de la nota (+ el link en el texto) para que SIEMPRE salga la imagen correcta —
    Facebook no puede leer la og:image de una nota de Wix recién publicada y devolvería la
    misma foto para todas. Postea TODAS las notas de la carpeta (sin tope de cantidad); si
    alguna no se pudo, avisa por mail. Instagram NO se toca (sigue con el carrusel).
    Registro propio `.fb.json` para no duplicar entre corridas."""
    if not _fb_individual_activo():
        return
    # Notas de la carpeta que se cayeron por no tener foto que coincida (no se postean).
    sin_foto = _docx_sin_nota(posts_folder, notes)

    fb_ledger = _load_fb_ledger(posts_folder)
    pending = [n for n in notes if n["key"] not in fb_ledger]
    if not pending:
        logger.info("[facebook] las notas de hoy ya se postearon. Nada que hacer.")
        if not dry_run and sin_foto:
            _avisar_notas_no_posteadas(sin_foto, [], [])
        return
    pending.sort(key=_orden)
    subir_foto = _fb_foto_activo()
    modo = ("placa + link" if _fb_placa_activa() else "foto + link") if subir_foto else "solo link"
    # El lugar de cada nota en la edición completa (no entre las pendientes): el color de Instagram.
    lugar = {n["key"]: k for k, n in enumerate(sorted(notes, key=_orden))}
    logger.info(f"[facebook] {len(pending)} nota(s) para postear ({modo}, una por una)…")

    sin_url, errores = [], []
    intervalo = _fb_intervalo_para(len(pending))
    logger.info(f"[facebook] una nota cada {intervalo / 60:.1f} min")
    ultimo = None
    # 2026-11-02: la misma nota estaba DOS veces en la carpeta (Angelina Reyes, dos .docx con el mismo
    # titular): se cargó dos veces en la web y Facebook la habría posteado dos veces. Un titular que ya
    # salió en esta corrida no se repite; se anota como hecho.
    titulares_vistos = set()
    for i, note in enumerate(pending):
        volanta, titular, cuerpo = _parse_nota(note["docx"])
        if not titular:
            titular = note.get("titular") or note["title"]
        wix_title = f"{volanta} — {titular}" if volanta else titular
        clave_titular = wix._slugify(wix_title)
        if clave_titular in titulares_vistos:
            logger.warning(f"[facebook] «{titular[:40]}» está dos veces en la carpeta: sale una sola vez.")
            if not dry_run:
                fb_ledger.add(note["key"])
                _save_fb_ledger(posts_folder, fb_ledger)
            continue
        url = wix.url_de_nota(wix_title)
        if not url:
            logger.error(f"[facebook] no encontré la URL web de «{titular[:40]}» "
                         f"(se reintenta la próxima corrida).")
            sin_url.append(titular[:60])
            continue
        titulares_vistos.add(clave_titular)

        # El reel se arma ANTES de esperar el turno: el armado (IA + video) no corre la grilla.
        mp4 = None
        if _fb_va_en_reel(volanta, titular, cuerpo):
            try:
                mp4 = _armar_reel_fb(note, volanta, titular, cuerpo, cuerpo[0] if cuerpo else "", i)
            except Exception as e:  # noqa: BLE001 — sin reel, la nota sale en foto
                logger.warning(f"[facebook] no pude armar el reel de «{titular[:40]}» ({e}): sale en foto")
        # La placa y el texto también se arman antes de esperar el turno (los dos pueden usar la IA).
        placa, caption = None, ""
        if subir_foto:
            placa = _placa_fb(note, volanta, titular, cuerpo, lugar[note["key"]])
            caption = _caption_fb_largo(volanta, titular, url, cuerpo)
        if dry_run:
            logger.info(f"[facebook][dry-run] postearía [{'reel' if mp4 else modo}] «{titular[:40]}» → {url}"
                        + (f" ({mp4})" if mp4 else "") + (f"\n{placa}\n{caption}" if subir_foto else ""))
            continue

        # Una cada `intervalo` desde la anterior que salió (la primera, enseguida).
        if ultimo is not None:
            falta = ultimo + intervalo - time.monotonic()
            if falta > 0:
                time.sleep(falta)
        if mp4 is not None and _fb_hay_lugar_reel():
            try:
                _publicar_reel_fb(_con_pregunta(_caption_fb_reel(volanta, titular, url, cuerpo[0] if cuerpo else ""),
                                                titular, cuerpo), mp4)
                ultimo = time.monotonic()
                fb_ledger.add(note["key"])
                _save_fb_ledger(posts_folder, fb_ledger)
                logger.info(f"[facebook] OK [reel] — «{titular[:40]}» → {url}")
                continue
            except Exception as e:  # noqa: BLE001 — el reel no salió: va la foto, como siempre
                logger.error(f"[facebook] el reel de «{titular[:40]}» FALLÓ ({e}): sale en foto")
        try:
            if subir_foto:
                # Subimos la placa de Instagram (o la FOTO PROPIA) → la imagen SIEMPRE es la correcta.
                img = placa or _prepare_image(note["image"])
                try:
                    facebook.publish(_con_pregunta(caption, titular, cuerpo), img)
                finally:
                    if img != note["image"] and Path(img).exists():
                        Path(img).unlink()
            else:
                facebook.publish_link(url)  # SOLO el link (FB arma la tarjeta él mismo)
            ultimo = time.monotonic()
            fb_ledger.add(note["key"])
            _save_fb_ledger(posts_folder, fb_ledger)  # guarda tras cada uno (resiliente)
            logger.info(f"[facebook] OK [{modo}] — «{titular[:40]}» → {url}")
        except Exception as e:
            logger.error(f"[facebook] FALLÓ — «{titular[:40]}»: {e}")
            errores.append(f"{titular[:50]} ({e})")
            continue

    if not dry_run:
        _avisar_notas_no_posteadas(sin_foto, sin_url, errores)


def _x_activo() -> bool:
    """X solo se activa si X_ACTIVO está explícitamente en 1/true. Apagado por
    defecto porque X pide un plan con créditos para postear (la API devuelve
    402 Payment Required sin él); prenderlo recién cuando el plan lo permita."""
    return str(get("X_ACTIVO") or "").strip().lower() in ("1", "true", "si", "sí", "on")


def _x_delay() -> int:
    try:
        return max(0, int(get("X_DELAY_SECONDS") or 5))
    except ValueError:
        return 5


def _postear_nota_x(note: dict, volanta: str, titular: str, primer: str,
                    wix_url: str, x_ledger: set[str], posts_folder: Path,
                    dry_run: bool) -> bool:
    """Tuitea UNA nota (título + resumen + foto + link). Devuelve True si tuiteó."""
    if not _x_activo() or note["key"] in x_ledger:
        return False
    from platforms import twitter
    titulo = f"{volanta} — {titular}" if volanta else titular
    resumen = _resumen_caption(primer, max_chars=180, tope=180)    # X: 280 caracteres en total
    img = _prepare_image(note["image"])
    try:
        twitter.publish(titulo, resumen, img, wix_url=wix_url, dry_run=dry_run)
        if not dry_run:
            x_ledger.add(note["key"])
            _save_x_ledger(posts_folder, x_ledger)
        logger.info(f"[x] {'(dry-run) ' if dry_run else ''}OK — «{titular[:40]}»")
        return True
    except Exception as e:
        logger.error(f"[x] FALLÓ — «{titular[:40]}»: {e}")
        return False
    finally:
        if img != note["image"] and img.exists():
            img.unlink()


# Abreviaturas que terminan en punto y NO cierran una oración («el Dr. Pérez», «Av. Sarmiento», «N.º 5»).
_ABREVIATURAS = {"dr", "dra", "sr", "sra", "srta", "av", "avda", "ing", "lic", "prof", "arq", "gral", "cnel", "tte",
                 "sgto", "cra", "cro", "dto", "depto", "nº", "n", "nro", "km", "aprox", "etc", "pág", "tel", "s.a",
                 "s.r.l", "e", "ej", "ee.uu", "uu", "hs", "min", "mts"}
_FIN_ORACION = re.compile(r"(?<=[.!?…])[\"»”']?\s+(?=[¿¡\"«“'(]?[A-ZÁÉÍÓÚÑÜ0-9])")


def _oraciones(texto: str) -> list:
    """Las oraciones del texto, sin partir en abreviaturas ni en números («1.500», «3.5»)."""
    t = " ".join((texto or "").split())
    if not t:
        return []
    salida, inicio = [], 0
    for m in _FIN_ORACION.finditer(t):
        previa = t[inicio:m.start()].rstrip("\"»”' ")
        ultima = previa.rsplit(" ", 1)[-1].rstrip(".").lower()
        if previa.endswith(".") and (ultima in _ABREVIATURAS or (len(ultima) == 1 and ultima.isalpha())):
            continue
        salida.append(t[inicio:m.start()].strip())
        inicio = m.end()
    salida.append(t[inicio:].strip())
    return [o for o in salida if o]


def _resumen_caption(texto: str, max_chars: int = 280, tope: int = 700) -> str:
    """Resumen para el caption en ORACIONES COMPLETAS (23/11/2026, el editor: «el texto descriptivo por lo general
    sale cortado … que termine la idea en una oración con sentido»): suma oraciones enteras mientras entren en
    `max_chars`; si la primera sola ya es más larga, va ENTERA igual (hasta `tope`: Instagram admite 2.200). Nunca
    corta una oración por la mitad ni pone puntos suspensivos."""
    salida = ""
    for o in _oraciones(texto):
        if not salida:
            if len(o) > tope:
                # Una «oración» de más de 700 caracteres es un párrafo sin puntos: se corta en la última pausa
                # (punto y coma, dos puntos o coma) y se cierra con punto.
                corte = o[:tope]
                idx = max(corte.rfind("; "), corte.rfind(": "), corte.rfind(", "))
                o = (corte[:idx] if idx > tope * 0.4 else corte.rsplit(" ", 1)[0]).rstrip(" ,;:") + "."
            salida = o
        elif len(salida) + 1 + len(o) <= max_chars:
            salida += " " + o
        else:
            break
    if salida and salida[-1] not in ".!?…\"»”)":
        salida += "."
    return salida


TITULAR_PLACA_MAX = 110          # caracteres que entran enteros en la placa (con el cuerpo mínimo de la letra)


def _titular_placa_comun(volanta: str, titular: str, cuerpo, hoy: str = "") -> str:
    """_titular_placa, pero el mismo en Instagram y en Facebook (utils/titulares_placa.py, 16/12/2026)."""
    t = " ".join((titular or "").split()).strip()
    if len(t) <= TITULAR_PLACA_MAX:
        return t
    from utils import titulares_placa
    return titulares_placa.compartido(t, lambda: _titular_placa(volanta, titular, cuerpo),
                                      **({"hoy": hoy} if hoy else {}))


def _titular_placa(volanta: str, titular: str, cuerpo, escribir=None) -> str:
    """El titular para las PLACAS (23/11/2026, el editor: «lo mismo para el titular que queda en placa, fijate que el
    del sacerdote quedó cortado»): si entra (hasta TITULAR_PLACA_MAX caracteres) va tal cual; si no, Gemini escribe
    uno corto y completo; si la IA falla, la primera oración (o hasta la última pausa) sin cortar palabras."""
    t = " ".join((titular or "").split()).strip()
    if len(t) <= TITULAR_PLACA_MAX:
        return t
    texto = "\n\n".join(cuerpo) if isinstance(cuerpo, (list, tuple)) else (cuerpo or "")
    if _resumen_ia_activo():
        try:
            if escribir is None:
                from utils import gemini
                escribir = gemini.titular_placa
            corto = " ".join((escribir(volanta, t, texto or t, max_chars=TITULAR_PLACA_MAX - 10) or "").split())
            corto = corto.strip().rstrip(".")
            if 25 <= len(corto) <= TITULAR_PLACA_MAX and not corto.endswith(("…", "...")):
                logger.info(f"[placa] titular largo ({len(t)}) → «{corto}»")
                return corto
        except Exception as e:  # noqa: BLE001 — el titular nunca frena la publicación
            logger.warning(f"[placa] no pude acortar el titular ({e}); va el respaldo")
    return _resumen_caption(t, TITULAR_PLACA_MAX, tope=TITULAR_PLACA_MAX).rstrip(".")


def _resumen_ok(resumen: str, max_chars: int) -> bool:
    """¿El resumen de la IA sirve? Que no esté vacío, que no sea larguísimo y que termine una oración."""
    r = (resumen or "").strip()
    return 80 <= len(r) <= max_chars + 120 and r[-1] in ".!?\"»”)" and not r.endswith("...")


def _resumen_ia_activo() -> bool:
    return (get("CARRUSEL_RESUMEN_IA") or "1").strip() != "0"


def _resumen_nota(volanta: str, titular: str, cuerpo, primer: str, max_chars: int = 360, escribir=None) -> str:
    """El resumen del texto de Instagram de una nota: lo escribe Gemini con toda la nota (dos o tres oraciones
    completas); si no puede, las oraciones enteras de la nota (_resumen_caption). CARRUSEL_RESUMEN_IA=0 apaga la IA."""
    texto = "\n\n".join(cuerpo) if isinstance(cuerpo, (list, tuple)) else (cuerpo or "")
    if _resumen_ia_activo():
        try:
            if escribir is None:
                from utils import gemini
                escribir = gemini.resumen_caption
            r = escribir(volanta, titular, texto or primer, max_chars=max_chars)
            if _resumen_ok(r, max_chars):
                return r
            if r:
                logger.warning(f"[instagram] el resumen de la IA no sirve ({len(r)} caracteres); van las oraciones")
        except Exception as e:  # noqa: BLE001 — el resumen nunca frena la publicación
            logger.warning(f"[instagram] no pude pedir el resumen ({e}); van las oraciones de la nota")
    return _resumen_caption(primer or texto, max_chars)


def _publicar_nota_wix(note: dict, volanta: str, titular: str, cuerpo: list, primer: str) -> str:
    """Sube UNA nota a Wix (portada + cuerpo). Si no falla, devuelve la URL de la
    nota (puede ser "" si Wix no la devolvió, pero igual fue exitosa); si falla,
    lanza excepción."""
    img = _prepare_image(note["image"])
    try:
        wix_title = f"{volanta} — {titular}" if volanta else titular
        body = titular + ("\n\n" + "\n\n".join(cuerpo) if cuerpo else "")
        body += "\n\n" + linea_canal_yt()  # invitación al canal de YouTube
        descripcion = (primer or titular)[:155]
        res = wix.publish(wix_title, body, img, page=note["page"], description=descripcion)
        return (res or {}).get("url", "") or ""
    finally:
        if img != note["image"] and img.exists():
            img.unlink()

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio",
         "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _fecha_larga(d: date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]}"


def _site() -> str:
    return sitio_web()


def _platforms() -> list[str]:
    raw = get("STORIES_PLATFORMS") or "instagram,facebook"
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def _carousel_platforms() -> list[str]:
    """Plataformas del CARRUSEL de notas. Por defecto usa STORIES_PLATFORMS, pero se puede
    acotar con CARRUSEL_PLATFORMS. Ej.: CARRUSEL_PLATFORMS=instagram → el carrusel NO se
    postea a Facebook (el usuario lo comparte a FB a mano). NO afecta al feed ni a las
    historias, que siguen con su propia config."""
    raw = get("CARRUSEL_PLATFORMS") or get("STORIES_PLATFORMS") or "instagram,facebook"
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def _carrusel_activo() -> bool:
    """Interruptor del posteo del carrusel a redes. CARRUSEL_ACTIVO=0 lo APAGA: las
    notas igual se cargan a la web (Wix) y a X, pero NO se postea el carrusel a
    Instagram/Facebook. Para reactivarlo: CARRUSEL_ACTIVO=1 (o borrar la variable)."""
    return (get("CARRUSEL_ACTIVO") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _historia_activa() -> bool:
    """Historia de IG con la portada del carrusel (pedido 2026-10-03). APAGADA desde el 19/10/2026
    (pedido del editor: «sacar carrusel único con todas las notas + historia»). CARRUSEL_HISTORIA=1 la
    vuelve a prender."""
    return (get("CARRUSEL_HISTORIA") or "0").strip().lower() in ("1", "true", "si", "sí", "on")


def _unico_fb_activo() -> bool:
    """El posteo ÚNICO de Facebook con todas las notas. APAGADO desde el 19/10/2026 (mismo pedido): las
    notas ya salen una por una en Facebook a las 7:00 (--notes-web). CARRUSEL_UNICO_FB=1 lo prende."""
    return (get("CARRUSEL_UNICO_FB") or "0").strip().lower() in ("1", "true", "si", "sí", "on")


def _individual_activo() -> bool:
    """Instagram: cada nota como su propio carrusel explicativo (18/10/2026). CARRUSEL_INDIVIDUAL=0
    vuelve al carrusel único con todas las notas."""
    return (get("CARRUSEL_INDIVIDUAL") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _reel_activo() -> bool:
    """Instagram: cada nota sale como REEL hecho con las mismas placas del carrusel explicativo (pedido del
    31/10/2026: «transformar los carruseles de las notas del diario de la mañana en reels»).
    02/11/2026 («volver carrusel los reels de la mañana»): de fábrica vuelve a ser CARRUSEL; CARRUSEL_REEL=1
    prende otra vez el reel."""
    return (get("CARRUSEL_REEL") or "0").strip().lower() in ("1", "true", "si", "sí", "on")


def _seg_por_placa() -> float:
    """Segundos que se ve cada placa en el reel (CARRUSEL_REEL_SEG, 6: lo que lleva leer una lámina)."""
    try:
        return max(3.0, float(get("CARRUSEL_REEL_SEG") or 6))
    except ValueError:
        return 6.0


def _reel_de_placas(placas: list) -> Path:
    """El reel de UNA nota: la portada con la foto y las láminas, una tras otra con fundido, en 4:5 (el
    tamaño de las placas) y con la placa de cierre de siempre. Las placas ya traen logo e isologo."""
    from video import build_slideshow, to_vertical_reel
    carpeta = Path(placas[0]).parent
    base = build_slideshow(placas, carpeta / "_base_reel.mp4", seg=_seg_por_placa(), alto=1350)
    return to_vertical_reel(base, carpeta / "reel.mp4", audio=False, compuesto=True, logo=False, alto=1350)


def _publicar_reel(caption: str, placas: list, colab=True) -> None:
    from utils.image_host import upload_to_imgbb
    from utils.video_host import upload_reel
    url = upload_reel(_reel_de_placas(placas))
    try:
        portada = upload_to_imgbb(Path(placas[0]))
    except Exception as e:  # noqa: BLE001 — sin portada propia Instagram usa el primer cuadro, que es la misma
        logger.warning(f"[instagram] no pude subir la portada del reel ({e}); va sin cover_url")
        portada = ""
    instagram.publish_reel(url, caption, cover_url=portada, colab=colab)


def _intervalo_seg() -> int:
    """Minutos entre una nota y la siguiente en Instagram (CARRUSEL_INTERVALO_MIN). 15 desde el 19/10/2026
    (pedido del editor: «que arranque a las 7am y se posteen cada 15 minutos»); antes, 5."""
    try:
        return max(0, int(float(get("CARRUSEL_INTERVALO_MIN") or 15) * 60))
    except ValueError:
        return 900


# X A LA PAR DE INSTAGRAM (pedido del editor, 20/10/2026: «necesito que en X se publiquen en el mismo
# horario que se publica en IG los posteos del diario»). Antes de la primera nota, el carrusel deja su
# PLAN —qué nota sale a qué hora— en state/carrusel_plan.json del repo (por la API de GitHub, en el
# momento) y despierta al distribuidor, que programa cada nota en Buffer para esa misma hora. Para que el
# distribuidor llegue, la primera nota sale CARRUSEL_PLAN_ADELANTO_MIN (5) después. CARRUSEL_PLAN_X=0 lo
# apaga (y el carrusel arranca enseguida, como antes).
PLAN_RUTA = "state/carrusel_plan.json"


def _plan_x_activo() -> bool:
    return (get("CARRUSEL_PLAN_X") or "1").strip().lower() in ("1", "true", "si", "sí", "on")


def _plan_adelanto_seg() -> int:
    try:
        return max(0, int(float(get("CARRUSEL_PLAN_ADELANTO_MIN") or 5) * 60))
    except ValueError:
        return 300


def plan_para_x(titulares: list, primera: datetime, intervalo: int) -> dict:
    return {"creado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "intervalo_seg": intervalo,
            "notas": [{"titular": t, "hora": (primera + timedelta(seconds=intervalo * k))
                       .astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
                      for k, t in enumerate(titulares)]}


def _avisar_plan_x(plan: dict, http=None) -> bool:
    """Sube el plan al repo y dispara el distribuidor. True si el plan quedó arriba. Nunca lanza: si
    falla, el carrusel sale igual y X sigue con su ritmo de siempre."""
    tok, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if http is None:
        if not (tok and repo):
            return False
        import requests as http
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{repo}"
    try:
        cuerpo = {"message": "Carrusel: plan de horarios para X [skip ci]", "branch": "main",
                  "content": base64.b64encode(json.dumps(plan, ensure_ascii=False, indent=1)
                                              .encode("utf-8")).decode("ascii")}
        subido = False
        for _intento in range(3):
            r = http.get(f"{api}/contents/{PLAN_RUTA}", headers=h, params={"ref": "main"}, timeout=30)
            if r.status_code == 200:
                cuerpo["sha"] = r.json().get("sha")
            p = http.put(f"{api}/contents/{PLAN_RUTA}", headers=h, json=cuerpo, timeout=60)
            if p.status_code in (200, 201):
                subido = True
                break
            if p.status_code not in (409, 422):        # otro push en el medio: se reintenta
                break
        if not subido:
            logger.warning("[x] no se pudo dejar el plan del carrusel para X")
            return False
        d = http.post(f"{api}/actions/workflows/distribuidor.yml/dispatches", headers=h,
                      json={"ref": "main"}, timeout=30)
        logger.info(f"[x] plan del carrusel para X: {len(plan['notas'])} nota(s); distribuidor "
                    + ("despertado" if d.status_code in (200, 204) else f"sin despertar (HTTP {d.status_code})"))
        return True
    except Exception as e:  # noqa: BLE001 — X nunca frena el carrusel
        logger.warning(f"[x] no se pudo dejar el plan del carrusel para X: {e}")
        return False


# Colores intercalados (19/10/2026): cada nota del diario sale con el tema que sigue, blanco o grafito.
# 01/11/2026: y naranja (el del isologo, con la letra blanca), pedido del usuario.
TEMAS_INTERCALADOS = ("claro", "grafito", "naranja")


def _tema_de(i: int) -> str:
    return TEMAS_INTERCALADOS[i % len(TEMAS_INTERCALADOS)]


def _web_todavia_no(ahora=None) -> bool:
    """Desde el 19/10/2026 esta corrida arranca a las 7:00, a la par de la carga a la web (--notes-web).
    Hasta CARRUSEL_WEB_DESDE (08:30) no sube notas a Wix por su cuenta: las sube la de las 7 y, si
    corrieran las dos a la vez, una nota podría quedar duplicada en la web."""
    from datetime import datetime
    desde = (get("CARRUSEL_WEB_DESDE") or "08:30").strip()
    try:
        hh, mm = (int(x) for x in desde.split(":"))
    except ValueError:
        hh, mm = 8, 30
    ahora = ahora or datetime.now()
    return (ahora.hour, ahora.minute) < (hh, mm)


def _laminas_de_parrafos(cuerpo: list) -> list:
    """Respaldo si Gemini no contesta: los párrafos de la nota (desde el segundo; el primero va en la
    portada), uno por lámina, hasta 5."""
    salida = []
    for par in (cuerpo or [])[1:]:
        texto = _resumen_caption(par, 300)
        if len(texto) >= 60:
            salida.append({"titulo": "", "texto": texto})
        if len(salida) >= 5:
            break
    return salida


def _laminas_de_oraciones(cuerpo: list, palabras: int = 35) -> list:
    """Último respaldo (corresponsales, 4/11/2026): una nota tan corta que no da ni un párrafo aparte se
    parte por oraciones, para que el carrusel tenga al menos una lámina además de la portada."""
    bloques, actual = [], ""
    for oracion in re.split(r"(?<=[.!?])\s+", " ".join(cuerpo or []).strip()):
        if actual and len(f"{actual} {oracion}".split()) > palabras:
            bloques.append(actual)
            actual = oracion
        else:
            actual = f"{actual} {oracion}".strip()
    if actual:
        bloques.append(actual)
    return [{"titulo": "", "texto": _resumen_caption(b, 300)} for b in bloques[:5]]


def _carrusel_explicativo(note: dict, volanta: str, titular: str, cuerpo: list, primer: str,
                          site: str, escribir=None, tema: str = "claro", numerar: bool = True,
                          fotos_extra=(), portada_sola: bool | None = None) -> list:
    """Las placas del carrusel de UNA nota: la portada CON LA FOTO de la nota (la misma placa del carrusel
    de siempre) y las láminas que la explican, SOLO TEXTO (pedido del 18/10/2026: «la primera con imagen y
    las siguientes solo texto bien diseñado; no quiero carruseles sin fotos»). Sin foto de la nota no hay
    carrusel: ValueError, y la nota no sale en Instagram. `escribir(volanta, titular, texto)` →
    [{titulo, texto}] (Gemini). `numerar=False` (el reel): sin «01 / 04» ni «Deslizá y seguí leyendo»; abajo
    va «Seguí leyendo en <sitio>». `fotos_extra` (corresponsales, 3/11/2026): más fotos del envío, una por
    lámina en orden; las láminas que quedan sin foto van solo con texto. `portada_sola` (11/11/2026): la foto
    YA ES una placa armada (flyer, afiche): la portada es esa imagen entera, sin nuestro texto. None (16/12/2026,
    todos los carruseles): lo decide portada_sin_placa, o sea solo los afiches verticales y cuadrados; el apaisado
    lleva placa con el titular."""
    if not note.get("image") or not Path(note["image"]).is_file():
        raise ValueError("la nota no tiene foto propia: sin foto no sale el carrusel")
    if escribir is None:
        from utils import gemini
        escribir = gemini.laminas_explicativas
    laminas = escribir(volanta, titular, "\n\n".join(cuerpo)) or _laminas_de_parrafos(cuerpo)
    if portada_sola is None:
        portada_sola = numerar and portada_sin_placa(note["image"])
    afiche = not portada_sola and es_horizontal(note["image"]) and _es_afiche(note["image"])
    # Las demás fotos del envío, en su orden (16/12/2026): un afiche vertical o cuadrado va solo, en un lugar propio,
    # y la lámina que le tocaba pasa a la foto que sigue. Si no entran todas, se deja afuera el último afiche.
    plan, quedan, sueltos = [None], list(laminas), max(0, 9 - len(laminas))
    for f in fotos_extra:
        if numerar and portada_sin_placa(f):
            if sueltos:
                plan.append((f, None))
                sueltos -= 1
            else:
                logger.info(f"Carrusel: no entra el afiche {Path(f).name} (ya van 10)")
        elif quedan:
            plan.append((f, quedan.pop(0)))
    plan += [(None, l) for l in quedan]
    total = len(plan) if numerar else None
    # El compositor nombra el archivo por el texto (y el número): dos notas con láminas parecidas (o la
    # placa del carrusel de Facebook) se pisarían. Cada nota guarda las suyas en su propia carpeta, y cada
    # placa se mueve apenas sale (sin número, dos láminas sin título tendrían el mismo nombre).
    import hashlib
    import shutil
    propias, carpeta = [], None
    for i, parte in enumerate(plan, 1):
        idx = i if numerar else None
        foto, l = parte or (None, None)
        if parte and l is None:
            placa = compose_tapa_slide(foto)
        elif l is None and portada_sola:
            placa = compose_tapa_slide(note["image"])
        elif l is None:
            placa = compose_carrusel_slide(note["image"], volanta, titular, primer, site_url=site, idx=idx,
                                           total=total, tema=tema, afiche=afiche)
        else:
            placa = compose_lamina_carrusel(foto, volanta, l["titulo"], l["texto"], site, idx=idx, total=total,
                                            tema=tema, afiche=bool(foto) and es_horizontal(foto) and _es_afiche(foto))
        if carpeta is None:
            carpeta = placa.parent / "explicativo" / hashlib.sha1(note["key"].encode("utf-8")).hexdigest()[:12]
            carpeta.mkdir(parents=True, exist_ok=True)
        destino = carpeta / f"{i:02d}.jpg"
        shutil.move(str(placa), destino)
        propias.append(destino)
    return propias


def _caption_individual(note: dict, volanta: str, titular: str, primer: str, site: str,
                        reel: bool = False, resumen=None, pregunta: str = "") -> str:
    """El texto de cada nota en Instagram: volanta, titular, un resumen, la invitación a deslizar (en el
    carrusel), la PREGUNTA para comentar (28/11/2026, utils/pregunta_final.py) y la WEB del diario (pedido del
    18/10/2026: nunca el link de la nota) + hashtags."""
    cabeza = f"{volanta.strip().upper()}\n📰 {titular}" if (volanta or "").strip() else f"📰 {titular}"
    partes = [cabeza]
    if resumen is None:
        resumen = _resumen_caption(primer, 280)
    if resumen:
        partes.append(resumen)
    if not reel:
        partes.append("👉 Deslizá para conocer los detalles.")
    if pregunta:
        partes.append(f"💬 {pregunta}")
    partes += [f"📲 Más noticias en {site}", _hashtags(note)]
    return "\n\n".join(p for p in partes if p)


def _instagram_individual(posts_folder: Path, notas: list, ledger: set, hoy: date, site: str,
                          dry_run: bool, escribir=None, dormir=time.sleep, reloj=time.monotonic,
                          publicar_reel=None) -> int:
    """Publica cada nota como su propio carrusel explicativo en Instagram —o, con _reel_activo(), como reel
    hecho con esas mismas placas—, una cada _intervalo_seg().
    `notas`: [(note, volanta, titular, cuerpo, primer)] en orden. Anota cada nota en el ledger apenas
    sale (una corrida cortada no repite las que ya salieron). Devuelve cuántas salieron."""
    reel = _reel_activo()
    publicar_reel = publicar_reel or _publicar_reel
    formato = "reel" if reel else "carrusel explicativo"
    armadas = []
    for k, (note, volanta, titular, cuerpo, primer) in enumerate(notas):
        try:
            placas = _carrusel_explicativo(note, volanta, titular, cuerpo, primer, site, escribir, _tema_de(k),
                                           numerar=not reel)
        except Exception as e:  # noqa: BLE001 — una nota que no se puede armar no frena a las otras
            logger.error(f"[instagram] no se pudo armar el carrusel de «{titular[:40]}»: {e}")
            continue
        resumen = _resumen_nota(volanta, titular, cuerpo, primer)       # una sola vez: sirve a los dos textos
        from utils import pregunta_final as PF
        preg = PF.pregunta(titular, " ".join([primer or ""] + list(cuerpo or []))) if not dry_run else ""
        armadas.append((note, titular, placas,
                        _caption_individual(note, volanta, titular, primer, site, reel, resumen=resumen,
                                            pregunta=preg),
                        _caption_individual(note, volanta, titular, primer, site, resumen=resumen, pregunta=preg)))
    intervalo = _intervalo_seg()
    logger.info(f"[instagram] {len(armadas)} nota(s) como {formato}, una cada {intervalo // 60} min")
    if dry_run:
        for note, titular, placas, caption, _cc in armadas:
            logger.info(f"[dry-run] «{titular[:50]}»: {len(placas)} placa(s)\n{caption}")
        return 0
    # X a la par (20/10/2026): el plan va primero; si quedó arriba, la primera nota espera al distribuidor.
    adelanto = 0
    if armadas and _plan_x_activo():
        adelanto = _plan_adelanto_seg()
        plan = plan_para_x([t for _n, t, _p, _c, _cc in armadas],
                           datetime.now(timezone.utc) + timedelta(seconds=adelanto), intervalo)
        if not _avisar_plan_x(plan):
            adelanto = 0
    inicio = reloj() + adelanto
    salieron, historia_hecha = 0, False
    for k, (note, titular, placas, caption, caption_carrusel) in enumerate(armadas):
        # Grilla fija (la hora del plan), aunque una publicación tarde.
        falta = inicio + intervalo * k - reloj()
        if falta > 0:
            dormir(falta)
        from utils import colab_agro
        colab = colab_agro.colab_de_nota(note)        # la nota 6: siempre en colab con agro (23/11/2026)
        if colab == "siempre":
            logger.info(f"[instagram] «{titular[:40]}» es la nota fija de agro: va en colab con @diarioyradioagro")
        try:
            if reel:
                try:
                    publicar_reel(caption, placas, colab=colab)
                except Exception as e:  # noqa: BLE001 — el reel no salió: la nota no se pierde, va en carrusel
                    logger.error(f"[instagram] el reel de «{titular[:40]}» FALLÓ ({e}); sale como carrusel")
                    instagram.publish_carousel(caption_carrusel, placas, colab=colab)
            else:
                instagram.publish_carousel(caption_carrusel, placas, colab=colab)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[instagram] «{titular[:40]}» FALLÓ: {e}")
            continue
        salieron += 1
        ledger.add(note["key"])
        _save_ledger(posts_folder, ledger)          # tras cada nota: un corte no repite lo hecho
        logger.info(f"[instagram] {formato} OK — «{titular[:40]}» ({len(placas)} placas)")
        # La historia con la portada (pedido 2026-10-03), con la primera que sale.
        if not historia_hecha and _historia_activa():
            historia_hecha = True
            try:
                instagram.publish_story(compose_carrusel_story(placas[0], _fecha_larga(hoy), len(armadas), site))
                logger.info("[instagram] historia de la portada OK")
            except Exception as e:  # noqa: BLE001
                logger.error(f"[instagram] historia de la portada FALLÓ: {e}")
    return salieron


def _orden(note: dict) -> int:
    """Número con que empieza el nombre del .docx (1, 2, 3…). Sin número → al final."""
    m = re.match(r"\s*(\d+)", note["docx"].name)
    return int(m.group(1)) if m else 9999


def _parse_nota(docx_path):
    """Lee el .docx y devuelve (volanta, titular, cuerpo_parrafos).

    Detecta si la nota EMPIEZA con volanta: si el primer párrafo es corto
    (kicker/categoría) y hay más párrafos, es volanta y el segundo es el titular;
    si el primero es largo, NO hay volanta y ese primer párrafo es el titular."""
    from docx import Document
    from utils import entidades
    paras = [entidades.texto(p.text).strip() for p in Document(str(docx_path)).paragraphs if p.text.strip()]
    if not paras:
        return "", "", []
    es_volanta = len(paras) >= 2 and (len(paras[0]) <= 55 or len(paras[0].split()) <= 7)
    if es_volanta:
        return paras[0], paras[1], paras[2:]
    return "", paras[0], paras[1:]


def _find_notes(posts_folder: Path, fecha: date | None = None) -> list:
    """Busca las notas del día. Soporta DOS estructuras dentro de la carpeta de la
    edición de hoy: (1) notas SUELTAS numeradas en la raíz (estructura nueva del
    carrusel) y, si no hay, (2) subcarpetas 'PÁGINA X' (estructura vieja). `fecha`: la edición de otro día."""
    ed = find_todays_edition(posts_folder, fecha)
    if ed is None:
        return []
    notes = []
    # (1) notas sueltas directamente en la carpeta de la edición (numeradas)
    for n in _pair_in_folder(ed):
        n["page"] = 0
        n["edition"] = ed.name
        n["key"] = f"{ed.name}|{n['docx'].name}"
        notes.append(n)
    # (2) compatibilidad: subcarpetas 'pagina X'
    if not notes:
        for sub in sorted(ed.rglob("*")):
            if sub.is_dir() and "pagina" in _normalize(sub.name):
                pg = _page_number(sub.name) or 0
                for n in _pair_in_folder(sub):
                    n["page"] = pg
                    n["edition"] = ed.name
                    n["key"] = f"{ed.name}|p{pg}|{n['docx'].name}"
                    notes.append(n)
    logger.info(f"{len(notes)} nota(s) encontrada(s) en la edición de hoy")
    return notes


def run_notes_carousel(posts_folder: Path, allowed_pages: set[int], dry_run: bool = False) -> None:
    # 31/12/2026: desde el 4/1/2027, seis carruseles por categoría, uno por hora de 7 a 12 (carruseles_categoria.py).
    # CARRUSEL_CATEGORIAS=0 vuelve a este carrusel, nota por nota.
    import carruseles_categoria
    if carruseles_categoria.de_noche() or carruseles_categoria.activo():
        carruseles_categoria.correr(posts_folder, dry_run=dry_run)
        return
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PUBLICACIÓN REAL"
    hoy = date.today()
    logger.info(f"=== Carrusel de notas [{modo}] — {hoy.isoformat()} — carpeta: {posts_folder} ===")

    if not dry_run and hoy.weekday() >= 5:  # 5=sábado, 6=domingo
        logger.info("Fin de semana: el carrusel de notas NO se publica (sáb/dom desactivado).")
        return

    notes = _find_notes(posts_folder)
    if not notes:
        logger.info("No se encontraron notas para el carrusel.")
        return

    ledger = _load_ledger(posts_folder)
    pending = [n for n in notes if n["key"] not in ledger]
    if not pending:
        logger.info("Todas las notas de hoy ya estaban publicadas. Nada que hacer.")
        return

    # Orden definido por el número al inicio del nombre del archivo
    pending.sort(key=_orden)
    logger.info("Orden del carrusel: " + " | ".join(f"{_orden(n)}·{(n.get('titular') or n['title'])[:30]}" for n in pending))

    site = _site()
    web_ledger = _load_web_ledger(posts_folder)
    x_ledger = _load_x_ledger(posts_folder)
    slides: list[Path] = []
    bajadas: list[tuple] = []  # (titular, primer_parrafo) para el caption
    datos: list[tuple] = []    # (note, volanta, titular, cuerpo, primer): Instagram nota por nota
    wix_ok = 0
    web_changed = False

    # IG admite hasta 10 slides: el carrusel lleva las primeras 10 notas por orden y el
    # contador va i/total_carrusel (p. ej. 10/10, no 10/14). Las notas 11+ igual se cargan
    # a la web/X más abajo; solo no tienen slide propio en el carrusel.
    MAX_CARRUSEL = 10
    total_carrusel = min(len(pending), MAX_CARRUSEL)
    # Estilo de cada placa (12/10/2026): las fotos horizontales alternan foto grande + titular en
    # mayúsculas (A) y foto chica + titular y bajada (B); las cuadradas/verticales van a sangre
    # con el titular en una caja que no tapa caras (C). Fondo blanco.
    estilos = estilos_carrusel([n["image"] for n in pending[:total_carrusel]])
    for i, note in enumerate(pending, 1):
        volanta, titular, cuerpo = _parse_nota(note["docx"])
        if not titular:
            titular = note.get("titular") or note["title"]
        primer = cuerpo[0] if cuerpo else ""
        placa = _titular_placa_comun(volanta, titular, cuerpo)    # el de la placa: entero, nunca cortado (23/11)
        datos.append((note, volanta, placa, cuerpo, primer))
        if i <= total_carrusel:
            try:
                slide = compose_carrusel_slide(note["image"], volanta, placa, primer, site_url=site,
                                               idx=i, total=total_carrusel, tema="claro",
                                               estilo=estilos[i - 1])
                slides.append(slide)
                bajadas.append((titular, primer))
            except Exception as e:
                logger.error(f"No se pudo componer el slide de «{titular[:40]}»: {e}")

        # Publicar la nota en Wix SOLO si la corrida de las 7:00 (--notes-web) no la
        # subió ya (evita duplicar en la web). Si se sube ahora, además se tuitea
        # (la corrida de las 7:00 ya la habría tuiteado).
        if note["key"] in web_ledger and not dry_run:
            logger.info(f"[wix] ya cargada a las 7:00 — se saltea «{titular[:40]}»")
        elif not dry_run and _web_todavia_no():
            logger.info(f"[wix] la sube la corrida de las 7:00 (--notes-web) — se saltea «{titular[:40]}»")
        else:
            try:
                wix_url = "" if dry_run else _publicar_nota_wix(note, volanta, titular, cuerpo, primer)
                if not dry_run:
                    wix_ok += 1
                    web_ledger.add(note["key"])
                    web_changed = True
                    logger.info(f"[wix] OK — «{titular[:40]}»")
            except Exception as e:
                logger.error(f"[wix] FALLÓ — «{titular[:40]}»: {e}")
                wix_url = None
            if wix_url is not None and _postear_nota_x(
                    note, volanta, titular, primer, wix_url, x_ledger, posts_folder, dry_run):
                if not dry_run:
                    time.sleep(_x_delay())

    if not dry_run and web_changed:
        _save_web_ledger(posts_folder, web_ledger)

    if not slides:
        logger.error("No se pudo componer ningún slide. Se aborta el carrusel.")
        return

    # La PORTADA del carrusel es SIEMPRE una nota (no hay slide-título aparte): la primera
    # nota por orden queda como portada/miniatura del feed. El máximo de 10 slides de IG ya
    # se aplicó al componer (total_carrusel), así que el contador marca i/total_carrusel.
    slides = slides[:MAX_CARRUSEL]

    # Caption (bajada): SOLO el titular de cada nota (pedido del usuario 2026-06-27):
    # nada de descripción/primer párrafo, así no quedan textos mal cortados. El que
    # quiere leer entra a la web. Máx ~3 renglones = el titular solo.
    bloques = [f"📌 {titular}" for titular, _ in bajadas]
    cuerpo_cap = "\n".join(bloques)

    tags = []
    for n in pending:
        for t in _hashtags(n).split():
            if t not in tags:
                tags.append(t)
    hashtags = " ".join(tags[:10])
    caption = (
        f"📰 Noticias de hoy — {_fecha_larga(hoy).capitalize()}\n\n"
        f"{cuerpo_cap}\n\n"
        f"📲 Seguí leyendo cada nota completa en nuestra web 👉 {site}\n"
        f"{linea_canal_yt()}\n\n"
        f"{hashtags}"
    )

    plats = _carousel_platforms()
    individual = _individual_activo() and "instagram" in plats
    if dry_run and individual:
        _instagram_individual(posts_folder, datos, ledger, hoy, site, dry_run=True)
    if dry_run:
        logger.info(f"[dry-run] carrusel de {len(slides)} slide(s): {[s.name for s in slides]}"
                    + (" (solo Facebook: Instagram va nota por nota)" if individual else ""))
        logger.info(f"[dry-run] caption:\n{caption}")
        if _historia_activa():
            try:
                historia = compose_carrusel_story(slides[0], _fecha_larga(hoy), len(slides), site)
                logger.info(f"[dry-run] historia IG con la portada: {historia}")
            except Exception as e:
                logger.error(f"[dry-run] no se pudo componer la historia del carrusel: {e}")
        logger.info("=== Carrusel de notas: fin (dry-run) ===")
        return

    if not _carrusel_activo():
        logger.info("Carrusel a redes DESACTIVADO (CARRUSEL_ACTIVO=0): las notas se "
                    "cargaron a la web, pero NO se postea el carrusel a Instagram/Facebook.")
        logger.info("=== Carrusel de notas: fin (carrusel apagado) ===")
        return

    algun_ok = False
    # Con Instagram nota por nota, el posteo único de Facebook se anota aparte (si no, una nota que no
    # salió en Instagram haría repetir el de Facebook en la corrida siguiente).
    marca_fb = f"{pending[0].get('edition') or hoy.isoformat()}|facebook_carrusel"

    if "facebook" in plats and _unico_fb_activo() and not (individual and marca_fb in ledger):
        try:
            facebook.publish_multi(caption, slides)
            algun_ok = True
            logger.info("[facebook] carrusel OK")
            if individual:
                ledger.add(marca_fb)
                _save_ledger(posts_folder, ledger)
        except Exception as e:
            logger.error(f"[facebook] carrusel FALLÓ: {e}")
    if individual:
        n = _instagram_individual(posts_folder, datos, ledger, hoy, site, dry_run=False)
        logger.info(f"=== Carrusel de notas: fin — {n}/{len(datos)} nota(s) en Instagram. Wix OK: {wix_ok} ===")
        return
    ig_ok = False
    if "instagram" in plats:
        try:
            instagram.publish_carousel(caption, slides, colab=False)  # varias notas juntas: sin colab
            algun_ok = ig_ok = True
            logger.info("[instagram] carrusel OK")
        except Exception as e:
            logger.error(f"[instagram] carrusel FALLÓ: {e}")

    # Historia de IG con la portada del carrusel (pedido 2026-10-03, solo Instagram). Va
    # solo si el carrusel entró: invita a deslizarlo en el perfil. Si falla no voltea nada.
    # (La vieja historia-mosaico "Noticias de hoy" se sacó el 2026-06-23 y no vuelve.)
    if ig_ok and _historia_activa():
        try:
            historia = compose_carrusel_story(slides[0], _fecha_larga(hoy), len(slides), site)
            instagram.publish_story(historia)
            logger.info("[instagram] historia de la portada del carrusel OK")
        except Exception as e:
            logger.error(f"[instagram] historia de la portada del carrusel FALLÓ: {e}")

    if algun_ok:
        for n in pending:
            ledger.add(n["key"])
        _save_ledger(posts_folder, ledger)
        logger.info(f"{len(pending)} nota(s) registradas como publicadas. Wix OK: {wix_ok}/{len(pending)}.")
    else:
        logger.error("El carrusel de notas NO se pudo publicar — se reintentará la próxima corrida.")

    logger.info("=== Carrusel de notas: fin ===")


def run_notes_web(posts_folder: Path, allowed_pages: set[int], dry_run: bool = False) -> None:
    """Corrida de las 7:00 — carga las notas del día a la WEB (Wix) y las postea, una
    por una, a FACEBOOK (un posteo por nota). NO toca Instagram: IG sigue con el
    carrusel de las 10:00 (--notes-carousel). Así la nota está temprano en la web y en FB."""
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PUBLICACIÓN REAL"
    hoy = date.today()
    logger.info(f"=== Carga de notas a la WEB + Facebook [{modo}] — {hoy.isoformat()} — carpeta: {posts_folder} ===")

    notes = _find_notes(posts_folder)
    if not notes:
        logger.info("No se encontraron notas para cargar.")
        return

    web_ledger = _load_web_ledger(posts_folder)
    x_ledger = _load_x_ledger(posts_folder)
    pending = [n for n in notes if n["key"] not in web_ledger]
    pending.sort(key=_orden)

    if not pending:
        logger.info("Todas las notas de hoy ya estaban cargadas a la web.")
    else:
        logger.info(f"{len(pending)} nota(s) para cargar a la web.")

    ok = 0
    for note in pending:
        volanta, titular, cuerpo = _parse_nota(note["docx"])
        if not titular:
            titular = note.get("titular") or note["title"]
        primer = cuerpo[0] if cuerpo else ""
        if dry_run:
            logger.info(f"[dry-run] subiría a la web: «{(volanta + ' — ') if volanta else ''}{titular[:50]}»")
            _postear_nota_x(note, volanta, titular, primer, "", x_ledger, posts_folder, dry_run=True)
            continue
        try:
            wix_url = _publicar_nota_wix(note, volanta, titular, cuerpo, primer)
            web_ledger.add(note["key"])
            _save_web_ledger(posts_folder, web_ledger)  # guarda tras cada una (resiliente)
            ok += 1
            logger.info(f"[wix] OK — «{titular[:40]}»")
        except Exception as e:
            logger.error(f"[wix] FALLÓ — «{titular[:40]}»: {e}")
            continue
        # Compartir la nota en X (Twitter) con link a la nota recién publicada.
        if _postear_nota_x(note, volanta, titular, primer, wix_url, x_ledger, posts_folder, dry_run):
            time.sleep(_x_delay())

    logger.info(f"=== Carga a la web: fin — {ok}/{len(pending)} subida(s) ===")

    # Facebook: un posteo individual por nota (ledger .fb.json aparte; IG NO se toca).
    _postear_notas_facebook(posts_folder, notes, dry_run)
