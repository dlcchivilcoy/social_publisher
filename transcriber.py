"""Desgrabador audiovisual → nota web (Wix) + reel a Facebook e Instagram.

Pensado para correr en la NUBE (GitHub Actions), disparado por un Google Apps Script
cuando un colaborador sube un video (o una SUBCARPETA con video + fotos + texto) a la
carpeta de Drive «videos notas actualidad». NO usa tokens de Claude: la desgrabación la
hace Gemini (gratis), que recibe el VIDEO COMPLETO (audio + texto en pantalla + subtítulos
+ imágenes) más el contexto adjunto.

Dos etapas (flujo CON revisión):

  ETAPA 1 — `run_transcribe_video(file, uploader)`  (al subir):
    1. junta los adjuntos de la subcarpeta (fotos + texto) como contexto
    2. Gemini desgraba el video → {hay_noticia, volanta, titulo, texto, resumen, mejor_momento_seg}
    3. saca la foto de portada en el segundo más representativo que indica Gemini
    4. arma el reel vertical 9:16 (si no hay noticia, recortado a 1 min) y lo sube a un Release
    5. SI HAY NOTICIA: crea la nota como BORRADOR en Wix (foto + video nativo) y avisa
       SI NO HAY: NO crea nota web; deja listo solo el reel y avisa para decidir
    6. registra la fila de contabilidad

  ETAPA 2 — `run_publish_video(file)`  (al mover el video a APROBADAS):
    - Con noticia: publica la nota web + reel a FB/IG con el resumen de caption.
    - Sin noticia: la web queda SUSPENDIDA; sale SOLO el reel (sin texto).
"""
import json
import re
import smtplib
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from html import escape as _hesc
from pathlib import Path
from urllib.parse import quote

import requests

from platforms import facebook, instagram, wix
from utils.branding import link_nota, sitio_web
from utils.config import get
from utils.gemini import transcribe_to_nota
from utils.logger import get_logger
from utils.video_host import upload_reel
from video import best_parts_clip, duration_seconds, frame_at, remux_mp4, to_vertical_reel

logger = get_logger("transcriber")

LEDGER = Path(__file__).parent / ".videos_contabilidad.json"
WORK_DIR = Path(__file__).parent / "videos_preview"
WORK_DIR.mkdir(parents=True, exist_ok=True)    # 22/11/2026: varias rutas escriben acá sin crearla antes
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mpg", ".mpeg"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
TEXT_EXTS = {".txt", ".md", ".docx"}
REEL_MAX_SIN_NOTICIA = 60  # segundos: tope del reel cuando no se pudo desgrabar
# Más largo que esto no es un titular: es un párrafo puesto en su lugar. Medido sobre las
# 228 notas del ledger, el titular mediano tiene 70 caracteres y el 90% no pasa de 86; los
# 9 que se iban a 145, 205 y hasta 391 eran partes policiales pegados como título en el
# Word. Con ese tope no se toca ningún titular de verdad.
TITULAR_MAX = 110


# ── Helpers de entorno ────────────────────────────────────────────────────────
def _site() -> str:
    return sitio_web()


# Cuántas tarjetas, además del título, narran un reel vertical (9:16) de corresponsal.
NARRAR_VERTICAL = 3


def _hay_vertical(fotos) -> bool:
    """¿Alguna foto es vertical (más alta que ancha, ya enderezada)? Esas van a sangre en 9:16."""
    try:
        from PIL import Image, ImageOps
        for f in fotos:
            w, h = ImageOps.exif_transpose(Image.open(f)).size
            if h > w:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _caption_fb(caption: str, post_url: str) -> str:
    """El texto del reel en FACEBOOK lleva el LINK de la nota, no el dominio pelado (pedido
    2026-10-04): en Facebook el link se toca y abre la nota. En Instagram y TikTok el texto no
    tiene links clicables, así que ahí sigue el nombre del sitio.

    Reemplaza el dominio en el renglón «Seguí leyendo…»; si el texto no lo trae, suma el link
    antes de los hashtags. Sin nota publicada (Wix falló, video sin desgrabar) queda igual."""
    link = link_nota(post_url) if post_url else ""
    if not caption or not link:
        return caption
    site = _site()
    lineas = caption.split("\n")
    # Primero el renglón de la invitación: el dominio también puede aparecer en el cuerpo.
    for i, renglon in enumerate(lineas):
        if site in renglon and "leyendo" in renglon.lower():
            lineas[i] = renglon.replace(site, link, 1)
            return "\n".join(lineas)
    partes = caption.rstrip().split("\n\n")
    renglon = f"📲 Seguí leyendo la nota completa en {link}"
    if len(partes) > 1 and partes[-1].lstrip().startswith("#"):
        partes.insert(len(partes) - 1, renglon)
    else:
        partes.append(renglon)
    return "\n\n".join(partes)


def _platforms() -> list[str]:
    raw = get("STORIES_PLATFORMS") or "instagram,facebook"
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def _videos_folder() -> Path:
    return Path(get("VIDEOS_FOLDER") or (Path(__file__).parent / "videos"))


def _find_video(name: str, base: Path | None = None) -> Path | None:
    """Ubica el video bajado de Drive por nombre (en la raíz o en una subcarpeta);
    si no, agarra el más nuevo. `base` = carpeta donde buscar (default: la del diario;
    el desgrabador de la radio pasa su propia carpeta)."""
    folder = base or _videos_folder()
    if not folder.exists():
        return None
    if name:
        cand = folder / name
        if cand.exists():
            return cand
        for p in folder.rglob("*"):
            if p.is_file() and p.name == name:
                return p
    vids = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    return max(vids, key=lambda p: p.stat().st_mtime) if vids else None


def _slug(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (s or "")).strip("-").lower()
    return s[:40] or "reel"


IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# DECLARACIONES (2026-10-10): el audio de quien habla que manda un corresponsal por WhatsApp
# (las notas de voz llegan .ogg) con una foto o un video → reel de `declaracion.py`.
AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".amr"}


# VARIOS AUDIOS (07/11/2026, pedido del usuario: «que el bot acepte más de un audio y pueda unificarlos para
# la creación de reel»): el webhook ya los guardaba numerados en el orden en que llegaron (audio_…_01,
# audio_…_02); acá se unen en uno solo, con una pausa corta entre uno y otro. El unido vive en WORK_DIR (no
# en la carpeta de Drive) y se rearma igual en la etapa 2, que puede correr en otra máquina.
AUDIO_UNIDO = "decl_audio_unido_"
PAUSA_ENTRE_AUDIOS = 0.5


def _audios_de(carpeta: Path) -> list:
    """Los audios de una carpeta de corresponsal, por nombre (= en el orden en que llegaron)."""
    try:
        return [p for p in sorted(carpeta.iterdir()) if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
    except Exception:  # noqa: BLE001
        return []


def _unir_audios(audios: list, salida: Path) -> Path:
    """Un solo audio (AAC mono 44,1 kHz) con todos, en orden y con PAUSA_ENTRE_AUDIOS entre uno y otro."""
    import subprocess
    from video import _ffmpeg
    salida.parent.mkdir(parents=True, exist_ok=True)
    partes, etiquetas = [], ""
    for i in range(len(audios)):
        pausa = f",apad=pad_dur={PAUSA_ENTRE_AUDIOS}" if i < len(audios) - 1 else ""
        partes.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=mono{pausa}[a{i}]")
        etiquetas += f"[a{i}]"
    filtro = ";".join(partes) + f";{etiquetas}concat=n={len(audios)}:v=0:a=1[out]"
    cmd = [_ffmpeg(), "-y", "-loglevel", "error"]
    for a in audios:
        cmd += ["-i", str(a)]
    cmd += ["-filter_complex", filtro, "-map", "[out]", "-c:a", "aac", "-b:a", "96k", str(salida)]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0 or not salida.is_file() or salida.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg no pudo unir los audios: {(r.stderr or '').strip()[-300:]}")
    return salida


def _audio_de(carpeta: Path) -> Path | None:
    """El audio de una carpeta de corresponsal, o None. Si mandó varios, uno solo con todos (_unir_audios);
    si eso falla, el primero, como antes."""
    audios = _audios_de(carpeta)
    if len(audios) <= 1:
        return audios[0] if audios else None
    try:
        unido = _unir_audios(audios, WORK_DIR / f"{AUDIO_UNIDO}{_slug(carpeta.name)}.m4a")
        logger.info(f"Declaración con {len(audios)} audios: los uno en uno solo ({unido.name}).")
        return unido
    except Exception as e:  # noqa: BLE001
        logger.error(f"No pude unir los {len(audios)} audios de '{carpeta.name}' ({e}): uso solo el primero.")
        return audios[0]


def _textos_habla(habla: str) -> list:
    """Quién habla en cada audio, en orden, si el webhook preguntó uno por uno («Audio 1: …» en cada
    renglón del HABLA del contexto.txt). [] si es la respuesta de siempre, para un solo audio."""
    vistos = {}
    for linea in (habla or "").splitlines():
        m = re.match(r"\s*Audio\s+(\d+)\s*:\s*(.+?)\s*$", linea, re.IGNORECASE)
        if m:
            vistos[int(m.group(1))] = m.group(2)
    return [vistos[k] for k in sorted(vistos)]


def _nombre_y_cargo(texto: str) -> tuple:
    """«Néstor Dabi, secretario de Seguridad» → («Néstor Dabi», «secretario de Seguridad»)."""
    partes = re.split(r"\s*(?:,|\s[-–—]\s)\s*", " ".join((texto or "").split()), maxsplit=1)
    return partes[0].strip(" .-"), (partes[1].strip(" .") if len(partes) > 1 else "")


def _hablantes(carpeta: Path, habla: str) -> list:
    """[{desde, nombre, cargo, texto}]: quién habla en cada audio y en qué segundo del audio unido
    empieza. [] si no hay uno por audio (entonces la declaración es de una sola persona, como antes)."""
    textos, audios = _textos_habla(habla), _audios_de(carpeta)
    if len(textos) < 2 or len(textos) != len(audios):
        return []
    salida, t = [], 0.0
    for texto, a in zip(textos, audios):
        nombre, cargo = _nombre_y_cargo(texto)
        salida.append({"desde": round(t, 2), "nombre": nombre, "cargo": cargo, "texto": texto})
        t += float(duration_seconds(a) or 0) + PAUSA_ENTRE_AUDIOS
    return salida


def _habla_para_ia(hablantes: list) -> str:
    return ("\n".join(f"Audio {i + 1} (empieza en el segundo {h['desde']:.0f}): {h['texto']}"
                      for i, h in enumerate(hablantes))
            + "\nSon audios de personas distintas, uno detrás del otro: atribuí cada dicho a quien lo dice.")


def _nombres_juntos(hablantes: list) -> str:
    nombres = list(dict.fromkeys(h["nombre"] for h in hablantes if h.get("nombre")))
    return nombres[0] if len(nombres) == 1 else ", ".join(nombres[:-1]) + " y " + nombres[-1]


# CARRUSEL CRUZADO (07/11/2026, pedido del usuario: «si envían material cruzado, por ejemplo un video y
# varias fotos, armar un carrusel cruzado, donde primero vaya el video y le continúen las imágenes»). En
# INSTAGRAM el feed lleva un carrusel: el video (4:5, hasta 60 s) y después las fotos (4:5). Facebook no deja
# mezclar video y fotos en un posteo por API: ahí, en las historias, en YouTube y en TikTok sigue el reel.
# CORR_CARRUSEL_MIXTO=0 lo apaga. Si el carrusel falla, sale el reel como siempre.
CARRUSEL_MIXTO_MAX_SEG = 60
CARRUSEL_MIXTO_ANCHO, CARRUSEL_MIXTO_ALTO = 1080, 1350


def _carrusel_mixto_on() -> bool:
    return (get("CORR_CARRUSEL_MIXTO") or "1").strip() != "0"


def _material_mixto(video: Path | None) -> tuple:
    """([videos], [fotos]) de la carpeta de un corresponsal que mandó video Y fotos, en el orden en que
    llegaron; ([], []) si no es ese caso."""
    if not video or not _carrusel_mixto_on():
        return [], []
    _txt, fotos = _recolectar_adjuntos(video)
    if not fotos:
        return [], []
    videos = sorted((p for p in video.parent.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
                    key=lambda p: p.name)
    return videos, fotos


def _foto_4x5(src: Path, salida: Path) -> Path:
    """La foto ENTERA en 1080x1350, sobre ella misma difuminada (sin recortar a nadie)."""
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    W, H = CARRUSEL_MIXTO_ANCHO, CARRUSEL_MIXTO_ALTO
    img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    fondo = ImageOps.fit(img, (W, H), method=3).resize((W // 4, H // 4)).filter(ImageFilter.GaussianBlur(10))
    fondo = ImageEnhance.Brightness(fondo.resize((W, H), 3)).enhance(0.55)
    frente = ImageOps.contain(img, (W, H), method=3)
    fondo.paste(frente, ((W - frente.width) // 2, (H - frente.height) // 2))
    salida.parent.mkdir(parents=True, exist_ok=True)
    fondo.save(salida, "JPEG", quality=90)
    return salida


def _video_4x5(videos: list, salida: Path) -> Path:
    """El video (o los clips, uno detrás del otro) ENTERO en 1080x1350, sobre sí mismo difuminado, con su
    sonido y hasta CARRUSEL_MIXTO_MAX_SEG: lo que Instagram acepta en un carrusel."""
    import subprocess
    from video import _calidad, _ffmpeg, _sin_giro, concat_videos
    salida.parent.mkdir(parents=True, exist_ok=True)
    src = videos[0]
    if len(videos) > 1:
        src = concat_videos(videos, salida.with_name(salida.stem + "_unidos.mp4"))
    W, H = CARRUSEL_MIXTO_ANCHO, CARRUSEL_MIXTO_ALTO
    filtro = (f"[0:v]{_sin_giro()},split[a][b];"
              f"[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
              f"boxblur=8:2,scale={W}:{H},eq=brightness=-0.18[f];"
              f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease,setsar=1[v];"
              f"[f][v]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p[out]")
    cmd = [_ffmpeg(), "-y", "-loglevel", "error", "-i", str(src), "-t", str(CARRUSEL_MIXTO_MAX_SEG),
           "-filter_complex", filtro, "-map", "[out]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
           *_calidad(), "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart", str(salida)]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0 or not salida.is_file():
        raise RuntimeError(f"ffmpeg no armó el video del carrusel: {(r.stderr or '').strip()[-300:]}")
    return salida


# 10/11/2026 (pedidos del usuario: «utilizá la generación de placas con texto para explicar bien la nota; que se
# aproveche hasta 10 placas deslizables, primero los videos y al final las imágenes»; «el video lo estás subiendo
# sin placa y necesito que vayan con placas»; «mandé varios videos más que no tomó»; «las fotos cuadradas deberían
# tener la placa debajo y no al costado»). CADA video va en SU lámina (antes se unían en uno solo y se cortaba al
# minuto: de 6 videos salía el primer minuto) y todo lleva la placa del carrusel de la mañana. La forma manda
# (pedido del usuario: «cuando el video es 9:16 vertical la placa de texto va a la derecha; horizontal o cuadrado,
# abajo»): lo vertical va a la izquierda con el texto a la DERECHA (`story_image._placa_lateral`); lo horizontal o
# cuadrado, arriba con el texto ABAJO. Siempre entero, sobre sí mismo difuminado:
#   1. el primer video con la portada (volanta + titular + bajada),
#   2. los demás videos y después las fotos, cada uno con una lámina que explica la nota (Gemini),
#   3. si sobran láminas, van solo con texto entre los videos y las fotos.
# Hasta 10 en total, primero los videos. Si la nota no alcanza para las placas, va como antes (sin texto).
CARRUSEL_MIXTO_TOPE_VERTICAL = 16 / 9  # lo más alto que se le deja a la imagen de prueba (alto/ancho)


def _foto_primera_de_portada(video: Path) -> Path | None:
    """La foto que el vecino mandó antes que todo lo demás, en JPG derecho, para la portada de la nota web.
    None si lo primero fue un video o la carpeta no tiene la numeración por llegada."""
    try:
        videos, fotos = _material_mixto(video)
        primero = _primero_que_llego(videos, fotos, video.parent) if videos else None
        if primero is None or primero not in fotos:
            return None
        from PIL import Image, ImageOps
        destino = WORK_DIR / "portada_foto_corresponsal.jpg"
        ImageOps.exif_transpose(Image.open(primero)).convert("RGB").save(destino, "JPEG", quality=92)
        logger.info(f"Portada: la primera foto que mandó el corresponsal ({primero.name}).")
        return destino
    except Exception as e:  # noqa: BLE001 — cosmético: queda el cuadro del video
        logger.warning(f"No pude usar la primera foto de portada ({e}); va el cuadro del video.")
        return None


def _numero_llegada(p: Path) -> int:
    """El número del archivo (…_03.jpg → 3). Desde el 14/11/2026 el webhook numera por ORDEN DE LLEGADA,
    fotos y videos mezclados (contexto.txt: «NUMERACION: llegada»)."""
    m = re.search(r"_(\d+)\.[A-Za-z0-9]+$", p.name)
    return int(m.group(1)) if m else 10 ** 6


def _primero_que_llego(videos: list, fotos: list, carpeta: Path | None) -> Path | None:
    """Lo PRIMERO que mandó el vecino (foto o video), o None si la carpeta es de antes de la numeración por
    llegada (ahí no se sabe: queda como siempre, el video primero)."""
    ctx = _leer_contexto(carpeta) if carpeta else None
    if not ctx or (ctx.get("numeracion") or "").strip().lower() != "llegada" or not (videos or fotos):
        return None
    return min(list(videos) + list(fotos), key=_numero_llegada)


def _medios_mixto(videos: list, fotos: list, tope: int = 10, primero: Path | None = None) -> list:
    """[(ruta, es_video)] en el orden del carrusel: los videos primero, las fotos después, hasta `tope`.
    `primero` (14/11/2026, pedido del usuario: «pone primero en portada la primera foto/video que envíen»):
    lo que llegó primero va adelante, de portada, y el resto sigue como siempre."""
    medios = [(v, True) for v in videos] + [(f, False) for f in fotos]
    if primero is not None:
        adelante = [m for m in medios if m[0] == primero]
        medios = adelante + [m for m in medios if m[0] != primero]
    return medios[:tope]


def _aspecto_placa(w: int, h: int) -> tuple:
    """El tamaño de la imagen de prueba con que se arma la placa: la forma del material, así la placa decide como
    con una foto (vertical → texto a la derecha; horizontal o cuadrado → texto abajo)."""
    if not w or not h:
        return 1080, 810
    return (1080, max(300, round(1080 * min(h / w, CARRUSEL_MIXTO_TOPE_VERTICAL))))


def _hueco_placa(componer, w: int, h: int, salida_png: Path) -> tuple:
    """Arma la placa dos veces, con una imagen blanca y con una negra de la misma forma, y saca el HUECO donde va
    la imagen: (png RGBA de la placa con el hueco transparente, (x, y, ancho, alto) del hueco). Lo que la placa
    dibuja encima de la foto (logos, sombras) queda en el png con su transparencia."""
    import numpy as np
    from PIL import Image
    tmp = salida_png.parent
    tmp.mkdir(parents=True, exist_ok=True)
    capas = []
    for nombre, color in (("blanco", 255), ("negro", 0)):
        prueba = tmp / f"{salida_png.stem}_prueba_{nombre}.jpg"
        Image.new("RGB", (w, h), (color,) * 3).save(prueba, quality=95)
        capas.append(np.asarray(Image.open(componer(prueba)).convert("RGB"), dtype=np.float32))
        prueba.unlink(missing_ok=True)
    blanco, negro = capas
    dif = np.clip((blanco - negro).mean(axis=2), 0, 255)
    alfa = 1.0 - dif / 255.0                           # 0 = hueco (se ve la imagen), 1 = placa
    color = np.where(alfa[..., None] > 0.004, negro / np.maximum(alfa[..., None], 0.004), 0)
    rgba = np.dstack([np.clip(color, 0, 255), alfa * 255]).astype(np.uint8)
    Image.fromarray(rgba, "RGBA").save(salida_png)
    ys, xs = np.where(dif > 8)
    if not len(xs):
        raise ValueError("la placa no dejó lugar para la imagen")
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    return salida_png, (x0, y0, x1 - x0, y1 - y0)


def _foto_en_placa(foto: Path, placa_png: Path, caja: tuple, salida: Path) -> Path:
    """La foto ENTERA en el hueco, sobre ella misma difuminada, y la placa encima."""
    from PIL import Image, ImageFilter, ImageOps
    x, y, w, h = caja
    img = ImageOps.exif_transpose(Image.open(foto)).convert("RGB")
    fondo = ImageOps.fit(img, (w, h), method=3).filter(ImageFilter.GaussianBlur(24))
    frente = ImageOps.contain(img, (w, h), method=3)
    fondo.paste(frente, ((w - frente.width) // 2, (h - frente.height) // 2))
    placa = Image.open(placa_png).convert("RGBA")
    lienzo = Image.new("RGBA", placa.size, (0, 0, 0, 255))
    lienzo.paste(fondo, (x, y))
    lienzo.alpha_composite(placa)
    salida.parent.mkdir(parents=True, exist_ok=True)
    lienzo.convert("RGB").save(salida, "JPEG", quality=92)
    return salida


def _video_en_placa(video_src: Path, placa_png: Path, caja: tuple, salida: Path) -> Path:
    """El video ENTERO en el hueco de la placa (sobre sí mismo difuminado), con su sonido y hasta
    CARRUSEL_MIXTO_MAX_SEG (lo que Instagram acepta en un carrusel)."""
    import subprocess
    from video import _calidad, _ffmpeg, _sin_giro
    x, y, w, h = caja
    w, h = w - w % 2, h - h % 2
    filtro = (f"[0:v]{_sin_giro()},split[a][b];"
              f"[a]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=20:2[f];"
              f"[b]scale={w}:{h}:force_original_aspect_ratio=decrease,setsar=1[v];"
              f"[f][v]overlay=(W-w)/2:(H-h)/2[m];"
              f"[m]pad={CARRUSEL_MIXTO_ANCHO}:{CARRUSEL_MIXTO_ALTO}:{x}:{y}:black[p];"
              f"[p][1:v]overlay=0:0:shortest=1,fps=30,format=yuv420p[out]")
    salida.parent.mkdir(parents=True, exist_ok=True)
    cmd = [_ffmpeg(), "-y", "-loglevel", "error", "-i", str(video_src), "-loop", "1", "-i", str(placa_png),
           "-t", str(CARRUSEL_MIXTO_MAX_SEG), "-filter_complex", filtro, "-map", "[out]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "veryfast", *_calidad(), "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
           "-shortest", "-movflags", "+faststart", str(salida)]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0 or not salida.is_file():
        raise RuntimeError(f"ffmpeg no armó el video con placa: {(r.stderr or '').strip()[-300:]}")
    return salida


def _laminas_mixto(volanta: str, titulo: str, texto: str, cuantas: int) -> list:
    """Hasta `cuantas` láminas [{titulo, texto}] que explican la nota: las de Gemini, que sabe cuántas imágenes
    hay (sin las que cuentan lo que falta); solo si Gemini no contesta, los párrafos de la nota. No se rellena
    con frases sueltas de lo que escribió el vecino (salían en MAYÚSCULAS y cortadas, prueba del 10/11/2026):
    las imágenes que sobran llevan la volanta y el titular."""
    from carrusel_notas import _laminas_de_oraciones, _laminas_de_parrafos
    from utils import gemini
    cuerpo = [p.strip() for p in (texto or "").split("\n") if p.strip()]
    laminas = _sin_faltantes(gemini.laminas_explicativas(volanta, titulo, texto, minimo=2, cuantas=cuantas))
    if not laminas:
        laminas = _laminas_de_parrafos(cuerpo) or _laminas_de_oraciones(cuerpo)
    return laminas[:cuantas]


def _placas_mixto(medios: list, clave: str, volanta: str, titulo: str, texto: str, resumen: str,
                  tema: str) -> list:
    """[(archivo, es_video)] del carrusel, cada uno con su placa: portada en el primero, una lámina en cada uno
    de los demás y las láminas que sobran, solo texto, entre los videos y las fotos. Hasta 10."""
    from story_image import compose_carrusel_slide, compose_lamina_carrusel
    from video import _dimensiones
    tope = instagram.MAX_CAROUSEL
    # 16/12/2026: los AFICHES verticales o cuadrados van solos y no gastan lámina; los apaisados, con placa.
    from carrusel_notas import _es_afiche, portada_sin_placa
    from story_image import es_horizontal
    solos = {str(r) for r, v in medios if not v and portada_sin_placa(r)}
    con_lamina = sum(str(r) not in solos for r, _ in medios[1:])
    laminas = _laminas_mixto(volanta, titulo, texto, min(tope - 1, max(2, con_lamina)))
    n_texto = max(0, min(len(laminas) - con_lamina, tope - len(medios)))
    quedan = list(laminas)
    # La portada es el primero de `medios` (lo primero que mandó el vecino, 14/11/2026); después los videos,
    # las láminas solo texto y las fotos, como siempre.
    resto = medios[1:]
    videos = [m for m in resto if m[1]]
    fotos = [m for m in resto if not m[1]]
    orden = medios[:1] + videos + [(None, False)] * n_texto + fotos      # None = lámina solo texto
    total = len(orden)
    sitio = _site()
    carpeta = WORK_DIR / f"carr_mixto_{clave}"
    carpeta.mkdir(parents=True, exist_ok=True)
    salida = []
    for i, (ruta, es_video) in enumerate(orden):
        idx = i + 1
        if ruta is not None and str(ruta) in solos:
            salida.append((_foto_4x5(ruta, carpeta / f"{idx:02d}.jpg"), False))
            continue
        lam = quedan.pop(0) if i and quedan else None
        if i == 0:
            componer = lambda p: compose_carrusel_slide(p, volanta, titulo, resumen, site_url=sitio,  # noqa: E731
                                                        idx=idx, total=total, tema=tema, estilo="A")
        elif lam:
            componer = lambda p, l=lam: compose_lamina_carrusel(p, volanta, l["titulo"], l["texto"],  # noqa: E731
                                                                sitio, idx=idx, total=total, tema=tema)
        else:   # más imágenes que láminas: la volanta y el titular, como la portada
            componer = lambda p: compose_carrusel_slide(p, volanta, titulo, "", site_url=sitio,  # noqa: E731
                                                        idx=idx, total=total, tema=tema, estilo="A")
        if ruta is None:
            destino = carpeta / f"{idx:02d}.jpg"
            import shutil
            shutil.copy(compose_lamina_carrusel(None, volanta, lam["titulo"], lam["texto"], sitio, idx=idx,
                                                total=total, tema=tema), destino)
            salida.append((destino, False))
            continue
        if not es_video and es_horizontal(ruta) and _es_afiche(ruta):
            import shutil
            destino = carpeta / f"{idx:02d}.jpg"
            placa = (compose_lamina_carrusel(ruta, volanta, lam["titulo"], lam["texto"], sitio, idx=idx, total=total,
                                             tema=tema, afiche=True) if lam else
                     compose_carrusel_slide(ruta, volanta, titulo, resumen if i == 0 else "", site_url=sitio, idx=idx,
                                            total=total, tema=tema, afiche=True))
            shutil.copy(placa, destino)
            salida.append((destino, False))
            continue
        if es_video:
            w, h = _dimensiones(ruta)
        else:
            from PIL import Image, ImageOps
            with Image.open(ruta) as im:
                w, h = ImageOps.exif_transpose(im).size
        aw, ah = _aspecto_placa(w, h)
        png, caja = _hueco_placa(componer, aw, ah, carpeta / f"{idx:02d}_placa.png")
        if es_video:
            salida.append((_video_en_placa(ruta, png, caja, carpeta / f"mixto_{clave}_{idx:02d}.mp4"), True))
        else:
            salida.append((_foto_en_placa(ruta, png, caja, carpeta / f"{idx:02d}.jpg"), False))
    return salida


def _publicar_carrusel_mixto(video: Path | None, caption: str, volanta: str = "", titulo: str = "",
                             texto: str = "", resumen: str = "", tema: str = "claro") -> dict | None:
    """El carrusel cruzado en Instagram: cada video y cada foto con su placa (ver arriba), o None si no
    corresponde. Si algo falla, levanta la excepción: el que llama publica el reel."""
    videos, fotos = _material_mixto(video)
    if not videos:
        return None
    clave = _slug(video.parent.name)
    medios = _medios_mixto(videos, fotos, instagram.MAX_CAROUSEL,
                           primero=_primero_que_llego(videos, fotos, video.parent))
    placas = []
    if titulo and texto:
        try:
            placas = _placas_mixto(medios, clave, volanta, titulo, texto, resumen, tema)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[instagram] carrusel cruzado: no pude armar las placas ({e}); va sin texto.")
    if not placas:
        placas = [(_video_4x5([r], WORK_DIR / f"carr_mixto_{clave}_v{i:02d}.mp4"), True) if v
                  else (_foto_4x5(r, WORK_DIR / f"carr_mixto_{clave}_{i:02d}.jpg"), False)
                  for i, (r, v) in enumerate(medios)]
    # En el orden de las placas (14/11/2026): si el vecino mandó primero una foto, la portada es esa foto.
    mezcla = [("video", upload_reel(p)) if v else ("imagen", p) for p, v in placas]
    urls = [x for t, x in mezcla if t == "video"]
    imagenes = [x for t, x in mezcla if t == "imagen"]
    res = instagram.publish_carousel(caption, imagenes, video_url=urls, mezcla=mezcla)
    logger.info(f"[instagram] carrusel cruzado OK: {len(urls)} video(s) + {len(imagenes)} placa(s) "
                f"(id={(res or {}).get('id', '')})")
    return res


def _audio_decl(carpeta: Path | None, decl: dict) -> Path | None:
    """El archivo del audio de una declaración ya procesada: el de la carpeta o, si eran varios, el unido
    (lo rearma si esta máquina no lo tiene). None si no está."""
    nombre = (decl or {}).get("audio", "")
    if not carpeta or not nombre:
        return None
    if (carpeta / nombre).is_file():
        return carpeta / nombre
    if nombre.startswith(AUDIO_UNIDO):
        unido = WORK_DIR / nombre
        if unido.is_file():
            return unido
        rearmado = _audio_de(carpeta)
        return rearmado if rearmado and rearmado.name == nombre else None
    return None


def _find_folder(name: str, base: Path | None = None) -> Path | None:
    """Ubica la SUBCARPETA de una nota-placa (Word + foto, sin video) por nombre.
    `base` = carpeta raíz donde buscar (default: la del diario)."""
    base = base or _videos_folder()
    if not base.exists():
        return None
    if name:
        cand = base / name
        if cand.is_dir():
            return cand
        for p in base.rglob("*"):
            if p.is_dir() and p.name == name:
                return p
    return None


def _es_titular(texto: str) -> bool:
    """¿Lo que vino es un TITULAR, o es un párrafo metido en su lugar?"""
    return bool((texto or "").strip()) and len(" ".join(texto.split())) <= TITULAR_MAX


def _asegurar_titulo(titulo: str, texto: str = "", resumen: str = "",
                     volanta: str = "") -> str:
    """Devuelve un TITULAR de verdad, deduciéndolo del texto completo si hace falta.

    Pedido del usuario (2026-09-20): «el título lo generás vos por deducción del texto
    completo que se envía si es que no lo hay, para que pueda salir como corresponde». Pasa
    con las foto-notas cuyo Word no trae título —el primer párrafo es directamente el parte
    policial— y con lo que llega sin nada.

    Solo se mete cuando el titular NO es un titular: si el que vino está bien, no se toca
    (ni se gasta una llamada a Gemini)."""
    if _es_titular(titulo):
        return " ".join(titulo.split())
    # De dónde deducirlo: el cuerpo de la nota; si no hay cuerpo, lo que vino como
    # «titular» —que ES el texto, por eso era tan largo—; y si tampoco, el resumen.
    fuente = (texto or "").strip() or (titulo or "").strip() or (resumen or "").strip()
    if not fuente:
        return " ".join((titulo or "").split())
    try:
        from utils import gemini
        nuevo = gemini.titular_desde_texto(fuente, volanta=volanta, max_chars=90)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude deducir el titular ({e}); dejo el que vino.")
        return " ".join((titulo or "").split())
    if nuevo:
        viejo = len(" ".join((titulo or "").split()))
        logger.info(f"La nota no traía titular ({viejo or 'ninguno'} caracteres en su lugar): "
                    f"deduje uno del texto → «{nuevo}»")
        return nuevo
    return " ".join((titulo or "").split())


def _parse_word(path: Path) -> tuple[str, str, list[str]]:
    """(volanta, titular, cuerpo) desde un .docx o .txt. 1er párrafo corto = volanta."""
    if path.suffix.lower() == ".txt":
        paras = [ln.strip() for ln in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines() if ln.strip()]
    else:
        from docx import Document
        paras = [p.text.strip() for p in Document(str(path)).paragraphs if p.text.strip()]
    if not paras:
        return "", "", []
    es_vol = len(paras) >= 2 and (len(paras[0]) <= 55 or len(paras[0].split()) <= 7)
    if es_vol:
        return paras[0], paras[1], paras[2:]
    return "", paras[0], paras[1:]


# ── Adjuntos de la subcarpeta (fotos + texto de contexto) ─────────────────────
def _leer_texto(path: Path) -> str:
    try:
        if path.suffix.lower() == ".docx":
            from docx import Document
            return "\n".join(p.text for p in Document(str(path)).paragraphs if p.text.strip())
        return path.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception as e:
        logger.warning(f"No se pudo leer el contexto {path.name}: {e}")
        return ""


def _recolectar_adjuntos(video: Path) -> tuple[str, list[Path]]:
    """Si el video está en una SUBCARPETA (no en la raíz de videos/), junta las fotos y
    textos hermanos como contexto. En la raíz no junta nada (evita mezclar notas)."""
    folder = video.parent
    try:
        if folder.resolve() == _videos_folder().resolve():
            return "", []
    except Exception:
        return "", []
    textos, imgs = [], []
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p == video:
            continue
        if p.name.lower() == "contexto.txt":
            continue  # lo parsea _leer_contexto() aparte (datos del corresponsal)
        ext = p.suffix.lower()
        if ext in TEXT_EXTS:
            t = _leer_texto(p)
            if t.strip():
                textos.append(t.strip())
        elif ext in IMAGE_EXTS:
            imgs.append(p)
    if textos or imgs:
        logger.info(f"Adjuntos en «{folder.name}»: {len(textos)} texto(s), {len(imgs)} foto(s)")
    return "\n\n".join(textos), imgs


# ── Contexto del corresponsal (contexto.txt que deja el bot de WhatsApp) ──────
FIRMA_DEFAULT = ("Material enviado por un colaborador de la Red de Corresponsales — "
                 "Diario La Campaña · Radio del Centro")
# HABLA: quién habla en el audio de una declaración (nombre y cargo, lo escribe el corresponsal).
# NUMERACION: «llegada» (14/11/2026) = los números de los archivos son el orden en que los mandó el vecino.
_CTX_KEYS = ("origen", "nombre", "celular", "lugar", "descripcion", "autorizacion", "habla", "numeracion")


def _firma_texto() -> str:
    return (get("CORRESPONSALES_FIRMA") or FIRMA_DEFAULT).strip()


def _leer_contexto(folder: Path) -> dict | None:
    """Si en la subcarpeta del video hay un `contexto.txt` con los datos del corresponsal
    (lo escribe el webhook de WhatsApp), lo parsea a un dict con las claves de `_CTX_KEYS`.
    Formato `CLAVE: valor` (DESCRIPCION puede ser multilínea). Devuelve None si no existe o
    no tiene el marcador ORIGEN."""
    try:
        cand = folder / "contexto.txt"
        if not cand.exists():
            return None
        raw = cand.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception as e:
        logger.warning(f"No se pudo leer contexto.txt: {e}")
        return None
    datos: dict[str, str] = {}
    actual = None
    for linea in raw.splitlines():
        m = re.match(r"\s*([A-Za-zÁÉÍÓÚÑ]+)\s*:\s*(.*)$", linea)
        if m and m.group(1).strip().lower() in _CTX_KEYS:
            actual = m.group(1).strip().lower()
            datos[actual] = m.group(2).strip()
        elif actual:  # continuación de un valor multilínea (ej. DESCRIPCION)
            datos[actual] = (datos[actual] + "\n" + linea.rstrip()).strip()
    if not datos.get("origen"):
        return None
    # El formulario de WhatsApp guardó una vez el RELATO como nombre (2026-10-04: un mensaje sin
    # texto —una reacción, una foto en HD— lo avanzó un paso y el texto de la nota cayó en
    # «nombre y apellido»). Salió una nota «Envío de un corresponsal» sin texto. Un nombre no
    # tiene renglones ni pasa de 7 palabras: si pasa eso, va a la descripción.
    nombre = datos.get("nombre", "")
    if _parece_relato(nombre):
        previa = datos.get("descripcion", "").strip()
        datos["descripcion"] = (previa + "\n\n" + nombre).strip() if previa else nombre
        datos["nombre"] = _nombre_conocido(datos.get("celular", ""))
        logger.warning(f"contexto.txt: el NOMBRE traía el relato ({len(nombre)} caracteres); "
                       f"lo paso a la descripción. Corresponsal: «{datos['nombre'] or '—'}».")
    return datos


def _parece_relato(texto: str) -> bool:
    t = (texto or "").strip()
    return "\n" in t or len(t) > 60 or len(t.split()) > 7


def _nombre_conocido(celular: str) -> str:
    """El nombre con que ese celular firmó antes (el más reciente que sea un nombre)."""
    propio = re.sub(r"\D", "", celular or "")[-10:]
    if len(propio) < 8:
        return ""
    for r in reversed(_leer_ledger()):
        n = (r.get("corresponsal_nombre") or "").strip()
        if (re.sub(r"\D", "", str(r.get("corresponsal_celular", "")))[-10:] == propio
                and n and not _parece_relato(n)):
            return n
    return ""


# ── Ledger de contabilidad ────────────────────────────────────────────────────
def _leer_ledger(path: Path | None = None) -> list[dict]:
    ledger = path or LEDGER
    if not ledger.exists():
        return []
    try:
        return list(json.loads(ledger.read_text(encoding="utf-8-sig")))
    except Exception:
        return []


def _guardar_ledger(rows: list[dict], path: Path | None = None) -> None:
    (path or LEDGER).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def _buscar_fila(rows: list[dict], file: str) -> dict | None:
    for row in rows:
        if row.get("file") == file:
            return row
    return None


# ── Aviso por mail ────────────────────────────────────────────────────────────
def _boton(url: str, texto: str, color: str = "#e2620c") -> str:
    return (f'<a href="{url}" style="display:inline-block;background:{color};color:#fff;'
            f'text-decoration:none;padding:12px 20px;border-radius:6px;font-family:Arial;'
            f'font-size:16px;margin:6px 6px 6px 0">{texto}</a>')


def _aviso_reel_pelado() -> str:
    """Cartel para el mail cuando el reel salió sin la marca del diario.

    Antes esto pasaba EN SILENCIO: si ffmpeg no podía con el filtergraph, el reel se
    rehacía pelado —sin isologo y sin placa— y solo quedaba una línea en el log de la
    nube, que nadie mira. El 2026-09-17 se publicó así y nos enteramos porque el usuario
    vio el video. Ahora se avisa donde se revisa."""
    try:
        from video import ultimo_reel_degradado
        deg = ultimo_reel_degradado()
    except Exception:                                            # noqa: BLE001
        return ""
    if not deg:
        return ""
    return (
        "<div style='border-left:4px solid #b00020;background:#fdecee;padding:12px 16px;"
        "margin:0 0 18px'>"
        "<b style='color:#b00020'>⚠️ Este reel salió " + _hesc(deg.get("nivel", "sin marca")) +
        ".</b><br>"
        "<span style='font-size:14px;color:#555'>No es lo normal: ffmpeg no pudo armarlo "
        "completo y el bot lo rehizo para no perder la publicación. "
        "Motivo: <code style='font-size:12px'>" + _hesc(deg.get("motivo", ""))[:400] +
        "</code></span></div>"
    )


def _html_aviso(intro_html: str, name: str, reel_url: str, draft_id: str, hay: bool) -> str:
    """Arma el cuerpo HTML del aviso con los botones (si hay APPROVE_WEBAPP_URL)."""
    intro_html = _aviso_reel_pelado() + intro_html
    webapp = get("APPROVE_WEBAPP_URL")
    tok = get("WEBAPP_TOKEN")
    t = f"&token={quote(tok)}" if tok else ""
    botones = ""
    if webapp:
        botones += _boton(f"{webapp}?action=approve&name={quote(name)}{t}", "✅ Aprobar y publicar")
        if reel_url:
            # Reproduce el reel dentro del navegador (web app) en vez de descargarlo.
            botones += _boton(f"{webapp}?action=preview&url={quote(reel_url)}{t}",
                              "👁️ Previsualizar video", color="#444")
        if hay and draft_id:
            botones += _boton(f"{webapp}?action=edit&draft={draft_id}{t}", "✏️ Corregir texto", color="#444")
            botones += _boton(f"{webapp}?action=delete&post={quote(draft_id)}{t}", "🗑️ Borrar borrador", color="#b00020")
    elif reel_url:
        botones += _boton(reel_url, "👁️ Ver el reel", color="#444")
    return (f'<div style="font-family:Arial;max-width:600px;color:#222;font-size:16px">'
            f'{intro_html}<div style="margin:22px 0">{botones}</div>'
            f'<p style="color:#777;font-size:13px">Si no ves los botones, aprobá moviendo el '
            f'video a la subcarpeta APROBADAS en Drive.</p></div>')


def _botones_foto(name: str, draft_id: str, reel_url: str) -> str:
    """Botones de revisión para los mails de FOTO (aprobar + previsualizar reel + corregir texto +
    borrar), iguales que en el mail de video. Reusa las acciones del endpoint web (`aprobar-video`):
    approve/preview/edit/delete. Corregir y borrar necesitan un borrador de Wix (draft_id);
    previsualizar necesita la URL del reel."""
    webapp = get("APPROVE_WEBAPP_URL"); tok = get("WEBAPP_TOKEN")
    if not webapp:
        return _boton(reel_url, "👁️ Ver el reel", color="#444") if reel_url else ""
    t = f"&token={quote(tok)}" if tok else ""
    b = _boton(f"{webapp}?action=approve&name={quote(name)}&kind=folder{t}", "✅ Aprobar y publicar")
    if reel_url:
        b += _boton(f"{webapp}?action=preview&url={quote(reel_url)}{t}", "👁️ Previsualizar reel", color="#444")
    if draft_id:
        b += _boton(f"{webapp}?action=edit&draft={quote(draft_id)}{t}", "✏️ Corregir texto", color="#444")
        b += _boton(f"{webapp}?action=delete&post={quote(draft_id)}{t}", "🗑️ Borrar borrador", color="#b00020")
    return b


def _tema_4x5(rows: list, fila: dict | None = None) -> str:
    """El tema del bloque del próximo reel 4:5 (pedido 2026-10-12: el bloque blanco y el grafito
    se ALTERNAN de un posteo al otro): el otro del último que quedó anotado en el ledger. Si la
    fila ya tiene uno (el de la previsualización de la etapa 1) se respeta: lo que se publica es
    lo que se revisó."""
    if fila and fila.get("tema_4x5"):
        return fila["tema_4x5"]
    from video import tema_siguiente
    ultimo = next((r.get("tema_4x5") for r in reversed(rows or []) if r.get("tema_4x5")), "")
    return tema_siguiente(ultimo)


def _reel_preview(fotos, slug: str, titular: str = "", resumen: str = "",
                  volanta: str = "", cuerpo: str = "", estilo: str = "",
                  tarjetas: list | None = None, tema: str = "") -> str:
    """Arma el reel de la/s foto/s y lo sube para poder PREVISUALIZARLO en la revisión (best-effort).
    Devuelve la URL o "" si falla (el mail sale sin ese botón).

    El reel definitivo se rearma al publicar. OJO (2026-09-18): desde que el reel lleva el
    TITULAR y el RESUMEN quemados, corregir el texto SÍ cambia el reel — antes no, porque la
    foto iba sin texto. Como el definitivo se arma después de leer la corrección, lo que se
    publica siempre lleva el texto corregido; lo único que puede quedar viejo es ESTA
    previsualización."""
    try:
        from video import foto_a_reel
        WORK_DIR.mkdir(exist_ok=True)
        reel_local = foto_a_reel(fotos, WORK_DIR / f"prev_{slug}.mp4", overlay=False,
                                 titular=titular, resumen=resumen, volanta=volanta,
                                 cuerpo=cuerpo, estilo=estilo, tarjetas=tarjetas, tema=tema)
        return upload_reel(reel_local)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar el reel de previsualización ({e}); el mail va sin ese botón.")
        return ""


def _enviar_aviso(asunto: str, cuerpo: str, html: str | None = None, destino: str = "") -> None:
    """Manda un mail al diario (reusa el SMTP del mailer). Best-effort. Si se pasa `html`,
    va como alternativa HTML (con botones). `destino` sobreescribe el destinatario (lo usa
    el desgrabador de la radio con VIDEOS_RADIO_NOTIFY_EMAIL)."""
    remitente = get("MAIL_FROM")
    password = get("MAIL_APP_PASSWORD")
    destino = (destino or "").strip() or get("VIDEOS_NOTIFY_EMAIL") or remitente
    if not remitente or not password or not destino:
        logger.warning("Sin credenciales de mail (MAIL_FROM/MAIL_APP_PASSWORD): no se manda el aviso.")
        return
    # BLINDADO: TODO (armar el mensaje + enviar) va dentro del try. Pase lo que pase —un asunto con
    # saltos de línea, un header inválido, el SMTP caído— este aviso NUNCA propaga la excepción, así
    # que jamás puede tumbar la corrida que lo llama. El aviso es best-effort: si falla, se loguea y
    # la corrida sigue. (Antes, `msg["Subject"]=asunto` con un \n reventaba ACÁ y abortaba todo.)
    try:
        host = get("SMTP_HOST") or "smtp.gmail.com"
        port = int(get("SMTP_PORT") or 587)
        nombre_from = get("MAIL_FROM_NAME") or "Diario La Campaña"
        msg = EmailMessage()
        msg["From"] = formataddr((nombre_from, remitente))
        msg["To"] = destino
        # Un Subject de mail NO admite saltos de línea (CR/LF) → los colapsamos a espacios.
        msg["Subject"] = " ".join(str(asunto or "").split()) or "Aviso · Diario La Campaña"
        msg.set_content(cuerpo)
        if html:
            msg.add_alternative(html, subtype="html")
        ctx = ssl.create_default_context()
        with smtplib.SMTP(host, port, timeout=60) as server:
            server.starttls(context=ctx)
            server.login(remitente, password)
            server.send_message(msg)
        logger.info(f"Aviso enviado a {destino}")
    except Exception as e:  # noqa: BLE001 — un aviso NUNCA debe tumbar la corrida
        logger.error(f"No se pudo enviar el aviso por mail (no corto la corrida): {e}")


def _descargar(url: str, destino: Path) -> Path:
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=180)
    r.raise_for_status()
    destino.write_bytes(r.content)
    return destino


def _avisar_nombre_repetido(nombre: str, fila: dict, kind: str = "nota") -> None:
    """Cuando una etapa-1 (video o foto-nota) se saltea porque el NOMBRE ya existe en el ledger
    (ya procesado), avisa por mail. Antes se quedaba MUDO y el colaborador no se enteraba de que
    su nota nueva se descartó por REUSAR un nombre ya usado (pasó 2026-07-27 con la carpeta «Moto»).

    Salvaguarda anti-aviso-falso: solo avisa si la entrada previa NO es de los últimos ~15 min.
    Así un doble disparo del MISMO ítem (mismo folder/archivo procesado recién en esta tanda) no
    genera un aviso falso; un nombre reusado de horas/días atrás sí lo genera."""
    fecha = fila.get("fecha_recibido") or fila.get("fecha_publicado") or ""
    try:
        reciente = (datetime.now() - datetime.fromisoformat(fecha)).total_seconds() < 900
    except (ValueError, TypeError):
        reciente = False
    if reciente:
        logger.info(f"'{nombre}' se salteó por nombre repetido, pero la entrada previa es reciente "
                    f"(probable doble disparo); no mando aviso.")
        return
    cuando = fecha[:10] if fecha else "antes"
    cuerpo = (
        f"Subiste una {kind} en «{nombre}», pero ese nombre YA se usó para otra nota "
        f"(registrada el {cuando}). El sistema deduplica por NOMBRE, así que la salteó para no "
        f"duplicar y por eso NO se creó el borrador.\n\n"
        f"➡️ Para que salga como nota NUEVA, ponela en una carpeta con un nombre DISTINTO "
        f"(cualquiera que no hayas usado antes) y volvé a subirla.\n\n"
        f"(El nombre de la carpeta es solo interno: no aparece en la nota.)"
    )
    html = (f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
            f"<h2 style='color:#b00020'>Nombre repetido: no se creó la nota</h2>"
            f"<p>Subiste una {kind} en «{_hesc(nombre)}», pero ese nombre <b>ya se usó</b> para otra "
            f"nota (registrada el {_hesc(cuando)}). Como el sistema deduplica por nombre, la "
            f"<b>salteó</b> para no duplicar y <b>no se creó el borrador</b>.</p>"
            f"<p>➡️ Para que salga como nota <b>nueva</b>, ponela en una carpeta con un "
            f"<b>nombre distinto</b> (cualquiera que no hayas usado) y volvé a subirla.</p>"
            f"<p style='color:#888;font-size:13px'>El nombre de la carpeta es solo interno: no "
            f"aparece en la nota.</p></div>")
    _enviar_aviso(f"Nombre repetido, no se creó la nota: {nombre}", cuerpo, html=html)


# ── ETAPA 1: preparar ─────────────────────────────────────────────────────────
def _scan_transcribe_video(uploader: str = "", dry_run: bool = False) -> None:
    """ESCANEO del desgrabador del diario: procesa TODOS los videos pendientes de «videos notas
    actualidad», del más viejo al más nuevo. Antes se agarraba SOLO el más nuevo (_find_video hace
    max(mtime)); si llegaban 2 casi juntos, el más viejo quedaba HUÉRFANO. Ahora se recorren todos.
    Cada video se procesa AISLADO en su try/except: si uno falla, se avisa por mail y se SIGUE con
    los demás (un video roto no bloquea a los otros ni tumba la corrida). El ledger evita reprocesar;
    guard de <60s para no agarrar una subida a medio terminar."""
    base = _videos_folder()
    if not base.exists():
        logger.error(f"No existe la carpeta de videos: {base}")
        return
    rows = _leer_ledger()
    vids = sorted([p for p in base.rglob("*")
                   if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
                  key=lambda p: p.stat().st_mtime)
    if not vids:
        logger.info("Scan diario: no hay videos en la carpeta.")
        return
    YA = ("borrador", "solo_reel", "publicado", "publicado_solo_reel")
    nuevos = 0
    for v in vids:
        fila = _buscar_fila(rows, v.name)
        if fila and fila.get("estado") in YA:
            continue
        if not dry_run and (time.time() - v.stat().st_mtime) < 60:
            logger.info(f"Scan: «{v.name}» recién modificado (<60s); lo dejo para el próximo escaneo.")
            continue
        logger.info(f"Scan: procesando «{v.name}»…")
        try:
            run_transcribe_video(file=v.name, uploader=uploader, dry_run=dry_run)
            nuevos += 1
        except Exception as e:  # noqa: BLE001 — un video roto NO frena a los demás
            logger.error(f"Scan: «{v.name}» falló pero sigo con los demás: {e}")
            if not dry_run:
                _enviar_aviso(
                    f"No pude procesar un video (seguí con los demás): {v.name}",
                    f"Falló el procesamiento de «{v.name}»: {str(e)[:300]}\n\n"
                    f"El resto de los videos se procesó igual. Reintentá éste re-subiéndolo a "
                    f"«videos notas actualidad» (o avisá y lo reintento).")
        rows = _leer_ledger()  # run_transcribe_video pudo guardar cambios en el ledger
    logger.info(f"=== Scan diario: fin ({nuevos} video(s) procesado(s)) ===")


def _solo_texto_on() -> bool:
    """¿Los videos de WhatsApp se arman solo con lo escrito, sin desgrabar? (2026-11-08).
    `CORR_SOLO_TEXTO=0` vuelve a desgrabar el audio."""
    return (get("CORR_SOLO_TEXTO") or "1").strip().lower() not in ("0", "no", "off")


def _nota_desde_texto(video: Path, escrito: str, lugar: str = "") -> dict:
    """La nota de un video de corresponsal SIN escuchar el audio: la redacción corrige lo que
    escribió el corresponsal (como en las fotos, `gemini.nota_desde_foto`) con un cuadro del video
    como apoyo visual. Si Gemini falla, va lo escrito tal cual: nunca se cae a la desgrabación."""
    cuadro = None
    try:
        from video import duration_seconds, frame_at
        d = float(duration_seconds(video) or 0)
        cuadro = frame_at(video, min(2.0, d / 3) if d else 0.5, WORK_DIR / f"cuadro_texto_{_slug(video.stem)}.jpg")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude sacar un cuadro del video para la redacción ({e}); va sin imagen.")
    try:
        from utils import gemini
        nota = gemini.nota_desde_foto(escrito, cuadro, lugar=lugar)
        logger.info("Video de corresponsal: nota armada SOLO con lo escrito (sin desgrabar el audio).")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Gemini no pudo redactar desde lo escrito ({e}); uso el texto del corresponsal crudo.")
        primera = escrito.strip().split("\n")[0].strip()
        nota = {"volanta": "", "titulo": primera[:80] or "Envío de un corresponsal",
                "texto": escrito.strip(), "resumen": escrito.strip()[:280]}
    nota["hay_noticia"] = True
    nota.setdefault("segmentos", [])
    nota.setdefault("zocalo", "")
    for k in ("volanta", "titulo", "texto", "resumen"):
        nota[k] = nota.get(k) or ""
    return nota


def run_transcribe_video(file: str = "", uploader: str = "", dry_run: bool = False) -> None:
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PROCESO REAL"
    logger.info(f"=== Desgrabar video [{modo}] — file='{file}' uploader='{uploader}' ===")

    # SIN --file = modo ESCANEO: procesar TODOS los pendientes (no solo el más nuevo), aislando cada
    # uno para que un video roto no frene a los demás. Con --file, procesa ese video puntual.
    if not file:
        return _scan_transcribe_video(uploader=uploader, dry_run=dry_run)

    video = _find_video(file)
    if not video:
        logger.error(f"No se encontró el video '{file}' en {_videos_folder()}.")
        return
    logger.info(f"Video: {video}")

    # #2 Corresponsal con VARIOS videos (2-3 clips cortos): SOLO el primero (por nombre) procesa el
    # grupo, concatenando todos en uno; los demás triggers saltean → varios videos = 1 sola nota.
    # `video_media` es el archivo que se le pasa a Gemini y al reel (el concatenado, o el mismo video).
    video_media = video
    grupo = []
    _ctx_g = _leer_contexto(video.parent)
    if _ctx_g and "corresponsal" in (_ctx_g.get("origen", "").lower()):
        grupo = sorted((p for p in video.parent.iterdir()
                        if p.is_file() and p.suffix.lower() in VIDEO_EXTS), key=lambda p: p.name)
    if len(grupo) > 1 and video.name != grupo[0].name:
        logger.info(f"Corresponsal multi-video: el grupo lo procesa «{grupo[0].name}»; salteo «{video.name}».")
        return
    # DECLARACIÓN (2026-10-10): el corresponsal mandó un AUDIO con el video → reel de declaración con
    # el video de fondo. Va por la CARPETA, como la foto de corresponsal (mismos botones, misma
    # etapa 2). Si la IA dice que el audio no es una declaración, sigue el desgrabado de siempre.
    if grupo and _audio_de(video.parent):
        if _corresponsal_foto_etapa1(video.parent, _ctx_g, uploader, dry_run, video=grupo[0]):
            return
        logger.info("El audio no sirvió como declaración: sigo con el video como siempre.")

    rows = _leer_ledger()
    fila = _buscar_fila(rows, video.name)
    YA = ("borrador", "solo_reel", "publicado", "publicado_solo_reel")
    if not dry_run and fila and fila.get("estado") in YA:
        logger.info(f"El video '{video.name}' ya fue procesado (estado={fila['estado']}). Nada que hacer.")
        _avisar_nombre_repetido(video.name, fila, kind="nota de video")
        return

    WORK_DIR.mkdir(exist_ok=True)
    # Cola/panel (Bloque B): queda anotado que este video ARRANCÓ. Si la corrida muere sin cerrarlo,
    # el vigía (`--watchdog`) lo ve trabado y avisa. Best-effort: nunca frena la publicación.
    if not dry_run:
        try:
            from utils import trabajos
            trabajos.empezar(video.name, "video-diario", f"--transcribe-video --file {video.name}")
        except Exception:  # noqa: BLE001
            pass
    if len(grupo) > 1:  # soy el primero del grupo → uno todos los clips cortos en un solo video
        try:
            from video import concat_videos
            video_media = concat_videos(grupo, WORK_DIR / f"grupo_{_slug(video.stem)}.mp4")
            logger.info(f"Corresponsal: uní {len(grupo)} videos cortos en «{video_media.name}».")
        except Exception as e:  # noqa: BLE001
            logger.error(f"No pude unir el grupo de videos ({e}); proceso solo «{video.name}».")
            video_media = video
    extra_text, imgs = _recolectar_adjuntos(video)
    adjuntos_txt = extra_text

    # Contexto del corresponsal (lo deja el bot de WhatsApp en contexto.txt). Si existe,
    # se firma el reel y se suman Lugar/Descripción al contexto que recibe Gemini.
    ctx = _leer_contexto(video.parent)
    es_corresponsal = bool(ctx and "corresponsal" in (ctx.get("origen", "").lower()))
    # SIN DESGRABAR (pedido 2026-11-08: «no me hagas desgrabación de audio a texto con el video
    # porque transcribís mal los nombres y apellidos, nombres propios o siglas; guiate por el texto
    # que se te envía»): lo que llega por WhatsApp se arma SOLO con lo escrito, como las fotos. La
    # IA ve del video una imagen (y, para ubicar las tarjetas en el tiempo, el video MUDO).
    escrito_corr = "\n\n".join(t for t in (adjuntos_txt.strip(),
                                           ((ctx or {}).get("descripcion") or "").strip()) if t)
    solo_texto = bool(es_corresponsal and escrito_corr and _solo_texto_on())
    if ctx:
        partes = []
        if ctx.get("lugar"):
            partes.append(f"Lugar del hecho: {ctx['lugar']}")
        if ctx.get("descripcion"):
            partes.append(f"Descripción aportada por el colaborador: {ctx['descripcion']}")
        if partes:
            extra_text = (extra_text + "\n\n" + "\n".join(partes)).strip()

    # Si Gemini falla del todo (saturado/cuota tras todos los reintentos), NO tiramos abajo
    # la corrida: avisamos por mail que no se pudo esta vez y salimos limpio (exit 0). El
    # video NO se marca como procesado → se puede reintentar (re-subiéndolo o a mano).
    try:
        # Lo que ESCRIBIÓ quien mandó el video es la base de la nota; la desgrabación, el
        # contexto (pedido del usuario 2026-09-26).
        if solo_texto:
            nota = _nota_desde_texto(video_media, escrito_corr, (ctx or {}).get("lugar", ""))
        else:
            nota = transcribe_to_nota(video_media, extra_text=extra_text, image_paths=imgs,
                                      escrito_base=True)
    except Exception as e:
        logger.error(f"No se pudo desgrabar «{video.name}» (Gemini falló tras reintentos): {e}")
        if not dry_run:
            _enviar_aviso(
                f"No pude desgrabar el video (reintentá): {video.name}",
                f"Gemini estaba saturado y no pude desgrabar «{video.name}» esta vez.\n\n"
                f"El video NO se perdió. Para reintentarlo, volvé a subirlo a la carpeta de "
                f"«videos notas actualidad» (o avisá y lo reintento).\n\nDetalle técnico: {str(e)[:200]}",
                html=(f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
                      f"<h2 style='color:#b00020'>No pude desgrabar el video</h2>"
                      f"<p>Gemini estaba saturado y no pude desgrabar «{_hesc(video.name)}» esta vez. "
                      f"<b>No se perdió nada.</b></p>"
                      f"<p>Para reintentarlo: volvé a subir el video a la carpeta de «videos notas "
                      f"actualidad», o avisá y lo reintento.</p>"
                      f"<p style='color:#888;font-size:13px'>Detalle: {_hesc(str(e)[:200])}</p></div>"))
        try:  # cola/panel: trabajo en ERROR (el vigia lo va a reportar)
            from utils import trabajos
            trabajos.terminar(video.name, ok=False, detalle=f"Gemini: {e}")
        except Exception:  # noqa: BLE001
            pass
        logger.info("=== Desgrabar video: fin (Gemini falló; se avisó por mail, sin marcar el video) ===")
        return

    hay = nota["hay_noticia"]
    volanta, titulo = nota["volanta"], nota["titulo"]
    texto, resumen = nota["texto"], nota["resumen"]

    # Corresponsal SIN desgrabar: si Gemini no pudo armar la nota (hay_noticia=False) pero el vecino
    # cargó una descripción en el formulario de WhatsApp, usamos ESA descripción como texto para que
    # igual salga a FB/IG/YouTube (con caption), PERO sin nota web (info no verificada, pedido del
    # usuario 2026-08-09). `corr_sin_web` fuerza hay=True (para que haya caption y salga a YouTube)
    # y evita crear el borrador de Wix (draft_id="" → en la etapa 2 la web se saltea).
    corr_sin_web = False
    if es_corresponsal and not hay and (ctx.get("descripcion") or "").strip():
        desc = ctx["descripcion"].strip()
        volanta = ""
        try:  # corregir gramática/redacción SIN cambiar la info (no reescribe/acorta/extiende)
            from utils import gemini
            corr = gemini.corregir_texto(desc, lugar=ctx.get("lugar", ""))
            titulo = corr.get("titulo") or (desc.split("\n")[0].strip()[:80] or "Envío de un corresponsal")
            texto = corr.get("texto") or desc
            resumen = corr.get("resumen") or desc[:280]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No pude corregir la descripción del vecino ({e}); la uso cruda.")
            titulo = desc.split("\n")[0].strip()[:80] or "Envío de un corresponsal"
            texto, resumen = desc, desc[:280]
        hay, corr_sin_web = True, True
        logger.info("Corresponsal sin desgrabar: uso la descripción del vecino (corregida) como texto (FB/IG/YT, sin web).")

    # Descripción del REEL: si el texto se pasa del largo que rinde en IG, resumen SEO (no un
    # corte a lo bruto). La NOTA WEB sigue con el texto completo: esto es solo el caption.
    if hay:
        resumen = _resumen_reel(titulo, texto, resumen, lugar=(ctx or {}).get("lugar", ""))

    # LA GRAFÍA LA MANDA LO ESCRITO (pedido del usuario 2026-09-20). Lo que se estampa en el
    # reel sale de acá, y un apellido mal escrito en un titular quemado en el video ya no se
    # arregla. Gemini tiene la instrucción de respetar el texto del colaborador, pero esto no
    # depende de que la cumpla: compara nombre por nombre y sigla por sigla contra lo que el
    # colaborador ESCRIBIÓ, y donde suena igual pero está escrito distinto, gana lo escrito.
    # Si no hay texto escrito, no hay contra qué comparar y no se toca nada.
    if hay and extra_text.strip():
        from utils import grafia
        _c = grafia.corregir_campos(
            {"volanta": volanta, "titular": titulo, "bajada": resumen, "texto": texto},
            extra_text)
        volanta, titulo = _c["volanta"], _c["titular"]
        resumen, texto = _c["bajada"], _c["texto"]

    # Y si no quedó un titular de verdad, se deduce del texto completo.
    if hay:
        titulo = _asegurar_titulo(titulo, texto, resumen, volanta)
    # Lo que llega por WhatsApp: volanta «Localidad · Tema» y titular de 6 a 12 palabras
    # (especificación editorial v1.0, pedido 2026-10-02). El video no lleva bajada.
    if hay and es_corresponsal:
        volanta, titulo, _bajada = _titulacion_espec(texto, titulo, volanta,
                                                     (ctx or {}).get("lugar", ""), extra_text,
                                                     _fecha_larga())

    # Todo lo que viene DESPUÉS de la desgrabación (portada, reel, subir el reel, borrador en
    # Wix, ledger) también puede fallar por un hipo de red / GitHub Release / Wix. Si algo de
    # esto se cae, NO dejamos morir la corrida en silencio: antes el run terminaba en error, sin
    # mail y sin marcar el video → como el Apps Script ya lo marcó "visto", NO se reintentaba y
    # el video se perdía. Ahora avisamos por mail y salimos limpio (exit 0), sin marcar el video
    # → se puede reintentar re-subiéndolo. (La desgrabación de Gemini ya está protegida arriba.)
    try:
        # NORMALIZAR LA FUENTE (una sola vez, en la puerta de entrada): hay videos de celular
        # con metadatos de color inválidos que hacen fallar TODO ffmpeg (portada, reel, audio)
        # con «Invalid color range». Se reparan acá, así ningún paso de abajo se entera.
        from video import asegurar_procesable, portada_segura
        video_media = asegurar_procesable(video_media, WORK_DIR)
        # PORTADA: paso COSMÉTICO — no puede voltear la nota. `portada_segura` no lanza nunca
        # (cascada: elección inteligente → cuadro sin filtros → thumbnail) y si aun así no sale,
        # más abajo se saca del REEL.
        cover = portada_segura(video_media, WORK_DIR / "portada.jpg")
        # Si el corresponsal mandó PRIMERO una foto (14/11/2026), esa es la portada de la nota.
        if es_corresponsal:
            cover = _foto_primera_de_portada(video) or cover
        slug = _slug(video.stem)

        # Reel para redes: VIDEO COMPLETO, sin recorte (pedido del usuario 2026-06-28).
        # Antes se recortaba a ~60s (mejores partes con noticia, o 60s sin noticia); se anuló:
        # ahora va el video entero, solo reencuadrado a vertical 9:16 para el formato reel.
        reel_path = WORK_DIR / f"reel_{slug}.mp4"
        # La firma del corresponsal ya NO se quema en el video (pedido 2026-08-05): va como TEXTO
        # al inicio de la descripción/caption en las 3 redes (se arma en run_publish_video). El
        # diario también va SIN overlay ni zócalo (2026-07-27): fondo difuminado + logo + placa.
        # El titular y el resumen van QUEMADOS en el reel (arriba, con el video abajo). Los
        # escribió Gemini al redactar la nota y ya pasaron por el corrector de grafía: acá no
        # se le pide nada nuevo. `cuerpo` es el texto de la nota: si el material es apaisado,
        # debajo de la foto queda fondo libre y ahí va su primera oración fuerte.
        # VARIOS videos de un corresponsal: se MONTAN (por cortes o con 2-3 cámaras a la vez,
        # lo decide Gemini; pedido del usuario 2026-10-03, ver `montaje.py`). Si el montaje no
        # sale, van uno detrás del otro como antes. `MONTAJE_VIDEOS=0` lo apaga.
        reel = None
        tema_reel = ""
        if (es_corresponsal and len(grupo) > 1
                and (get("MONTAJE_VIDEOS") or "1").strip().lower() not in ("0", "no", "off")):
            from montaje import montar
            from video import _bloque_on, tema_usado
            tema_usado(reset=True)
            base = montar(grupo, WORK_DIR / f"montaje_{slug}.mp4",
                          fuentes=(f"TÍTULO: {titulo}\nVOLANTA: {volanta}\nNOTA:\n{texto}\n\n"
                                   f"LO QUE ESCRIBIÓ EL CORRESPONSAL:\n{extra_text}"),
                          work_dir=WORK_DIR / f"montaje_{slug}",
                          tema=_tema_4x5(rows, fila), titulo=(volanta, titulo),
                          sin_audio=solo_texto)
            if base:
                # Con el bloque (2026-10-18), el isologo ya va en el bloque de cada tramo.
                reel = to_vertical_reel(base, reel_path, compuesto=True, estilo="corresponsal",
                                        logo=not _bloque_on())
                tema_reel = tema_usado()
        if reel is None:
            # Lo que llega por WhatsApp va con el diseño de los corresponsales: vertical a sangre
            # con cajas abajo, apaisado entero en 4:5. Y si el video da para más de una idea, la
            # tarjeta del título va dando paso a otras (pedido 2026-10-03; `TARJETAS_VIDEO=0`).
            tarjetas = None
            if (es_corresponsal and hay
                    and (get("TARJETAS_VIDEO") or "1").strip().lower() not in ("0", "no", "off")):
                try:
                    from video import duration_seconds as _dur
                    from utils import gemini as _g
                    from video import _dimensiones as _dims
                    d = float(_dur(video_media) or 0)
                    _w, _h = _dims(video_media)
                    vertical = bool(_w and _h and _h > _w)
                    # Vertical (9:16): las cajas NARRAN la noticia, desde los 8 s (2026-10-14).
                    if d >= (8 if vertical else 12):
                        tarjetas = _g.tarjetas_video(
                            video_media, d, volanta, titulo,
                            f"{texto}\n\nLO QUE ESCRIBIÓ EL CORRESPONSAL:\n{extra_text}",
                            narrar=vertical, sin_audio=solo_texto)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"No pude pedir las tarjetas del video ({e}).")
            # Lo apaisado sale 4:5 con el bloque blanco o el grafito, alternados (2026-10-12).
            from video import tema_usado
            tema_usado(reset=True)
            # Desde el 2026-10-18 los videos del DIARIO también («todos los posteos con el texto
            # abajo»): el mismo diseño, con el bloque. Las tarjetas que cambian, solo WhatsApp.
            reel = to_vertical_reel(video_media, reel_path, overlay=False,
                                    titular=titulo, resumen=resumen, volanta=volanta,
                                    cuerpo=texto, estilo="corresponsal",
                                    tarjetas=tarjetas, tema=_tema_4x5(rows, fila))
            tema_reel = tema_usado()

        # Última red: si no se pudo sacar la portada del video original (metadatos rotos), se
        # saca del REEL — que acaba de re-codificarse y por eso SIEMPRE tiene metadatos sanos.
        if cover is None:
            logger.warning("Sin portada del video original; la saco del reel ya armado.")
            cover = portada_segura(reel, WORK_DIR / "portada.jpg")
            if cover is None:
                logger.error("Tampoco pude sacar la portada del reel: la nota sigue SIN foto.")

        if dry_run:
            logger.info(f"[dry-run] hay_noticia={hay} | tramos={len(nota.get('segmentos', []))}\n"
                        f"  VOLANTA: {volanta}\n  TÍTULO: {titulo}\n  RESUMEN: {resumen}\n  TEXTO:\n{texto}")
            logger.info(f"[dry-run] Portada: {cover}  Reel: {reel}")
            logger.info("=== Desgrabar video: fin (dry-run) ===")
            return

        reel_url = upload_reel(reel)

        draft_id = ""
        if hay and not corr_sin_web:
            # La WEB lleva el video COMPLETO (no el reel recortado): se hostea aparte y se embebe.
            web_video_url = reel_url
            try:
                full = remux_mp4(video_media, WORK_DIR / f"video_{slug}.mp4")
                web_video_url = upload_reel(full)
            except Exception as e:
                logger.warning(f"No se pudo hostear el video completo para la web ({e}); uso el reel.")
            title = f"{volanta} — {titulo}" if volanta else titulo
            body = titulo + ("\n\n" + texto if texto else "")
            info = wix.crear_borrador(title, body, cover, page=0, description=resumen, video_url=web_video_url)
            draft_id = info["draft_id"]
            estado = "borrador"
        elif corr_sin_web:
            # Borrador SOLO para poder EDITAR/BORRAR el texto desde el mail (NO se publica en la web:
            # `sin_web` lo marca). Si Wix falla, sigue sin editar/borrar (solo aprobar + previsualizar).
            try:
                body = titulo + ("\n\n" + texto if texto else "")
                info = wix.crear_borrador(titulo, body, cover, page=0, description=resumen)
                draft_id = info["draft_id"]
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[wix] no pude crear el borrador de edición del corresponsal ({e}).")
            estado = "solo_reel"
        else:
            estado = "solo_reel"

        if fila is None:
            fila = {"file": video.name}
            rows.append(fila)
        fila.update({
            "uploader": uploader or fila.get("uploader", ""),
            "fecha_recibido": datetime.now().isoformat(timespec="seconds"),
            "hay_noticia": hay, "volanta": volanta, "titulo": titulo, "resumen": resumen,
            "texto": texto, "zocalo": nota.get("zocalo", ""), "draft_id": draft_id,
            "reel_url": reel_url, "estado": estado, "sin_web": corr_sin_web,
            # Lo que ESCRIBIÓ quien mandó el video: es la base de la descripción del posteo
            # (ver `_descripcion_redes`); la desgrabación queda solo como contexto.
            "escrito": extra_text,
        })
        if tema_reel:
            fila["tema_4x5"] = tema_reel
        if ctx:
            fila.update({
                "origen": ctx.get("origen", ""),
                "corresponsal_nombre": ctx.get("nombre", ""),
                "corresponsal_celular": ctx.get("celular", ""),
                "corresponsal_lugar": ctx.get("lugar", ""),
                "autorizacion": ctx.get("autorizacion", ""),
            })
        _guardar_ledger(rows)
        logger.info(f"Registrado (estado={estado}, draft_id={draft_id or '—'}"
                    + (f", corresponsal={ctx.get('nombre')}" if es_corresponsal else "") + ").")
    except Exception as e:
        if dry_run:
            raise  # en pruebas manuales queremos ver el error crudo
        logger.error(f"No se pudo preparar «{video.name}» tras desgrabar (reel/subida/Wix falló): {e}")
        _enviar_aviso(
            f"No pude preparar el video (reintentá): {video.name}",
            f"Desgrabé «{video.name}» pero fallé al armar/subir el reel o crear el borrador en "
            f"Wix.\n\nEl video NO se perdió. Para reintentarlo, volvé a subirlo a la carpeta de "
            f"«videos notas actualidad» (o avisá y lo reintento).\n\nDetalle técnico: {str(e)[:200]}",
            html=(f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
                  f"<h2 style='color:#b00020'>No pude preparar el video</h2>"
                  f"<p>Desgrabé «{_hesc(video.name)}» pero fallé al armar/subir el reel o crear el "
                  f"borrador en Wix. <b>No se perdió nada.</b></p>"
                  f"<p>Para reintentarlo: volvé a subir el video a «videos notas actualidad», o "
                  f"avisá y lo reintento.</p>"
                  f"<p style='color:#888;font-size:13px'>Detalle: {_hesc(str(e)[:200])}</p></div>"))
        try:  # cola/panel: trabajo en ERROR
            from utils import trabajos
            trabajos.terminar(video.name, ok=False, detalle=f"preparacion: {e}")
        except Exception:  # noqa: BLE001
            pass
        logger.info("=== Desgrabar video: fin (falló la preparación; se avisó por mail, sin marcar el video) ===")
        return

    # Quién mandó el material (corresponsal de WhatsApp si lo hay; si no, el uploader de Drive).
    if es_corresponsal:
        remitente = ctx.get("nombre", "") or "corresponsal"
        if ctx.get("celular"):
            remitente += f" · {ctx['celular']}"
        if ctx.get("lugar"):
            remitente += f" · {ctx['lugar']}"
        remitente += " · Red de Corresponsales"
    else:
        remitente = uploader or "desconocido"

    # Números habilitados (`CORRESPONSALES_DIRECTO`): sin mail de revisión, se publica en esta
    # misma corrida. Solo si hay nota (o la descripción del vecino): un video del que no se sacó
    # nada sigue yendo a revisión. El mail de ESTADO llega igual, con los links y el botón de
    # borrar de la web.
    directo = (not dry_run and es_corresponsal and (hay or corr_sin_web)
               and _publica_directo((ctx or {}).get("celular", "")))
    en_freno = False
    if directo:
        logger.info(f"Publicación DIRECTA, sin revisión: el número {ctx.get('celular')} está "
                    f"habilitado.")
        # Con freno (07/11/2026): al editor le llega «se publica en 10 minutos» por WhatsApp y lo publica
        # el reloj de Supabase (o él, con «Publicar ya»); si lo frena, le llegan los botones de revisión.
        from utils import editor_wa
        if editor_wa.freno(nombre=video.name, tipo="video", titulo=titulo, quien=ctx.get("nombre", ""),
                           reel_url=reel_url, draft_id=draft_id, celular=ctx.get("celular", "")):
            fila["publicacion_directa"] = True
            _guardar_ledger(rows)
            logger.info("Avisado al editor: se publica en 10 minutos, salvo que lo frene.")
            en_freno = True
    if directo and not en_freno:
        try:
            fila["publicacion_directa"] = True
            _guardar_ledger(rows)
            run_publish_video(file=video.name)
        except Exception as e:  # noqa: BLE001
            logger.error(f"La publicación directa falló ({e}); va el mail de revisión.")
            directo = False

    # Video + fotos de un corresponsal: avisar que en Instagram sale el carrusel cruzado.
    _v_mix, _f_mix = _material_mixto(video) if es_corresponsal else ([], [])
    _prim = _primero_que_llego(_v_mix, _f_mix, video.parent) if _v_mix else None
    _de_portada = ("la foto que mandó primero y después " if _prim is not None and _prim in _f_mix else "primero ")
    aviso_mixto = (f"<p>📸 En <b>Instagram</b> sale como <b>carrusel</b> de hasta 10: {_de_portada}"
                   f"{'el video' if len(_v_mix) == 1 else f'los {len(_v_mix)} videos'} y después las placas que "
                   f"explican la nota con {'la foto' if len(_f_mix) == 1 else 'las fotos'}. En Facebook, "
                   f"YouTube, TikTok y las historias sale el reel.</p>") if _v_mix else ""
    if directo:
        pass
    elif hay and not corr_sin_web:
        cuerpo = (
            f"Llegó un video para revisar: «{titulo}»\n"
            f"Enviado por: {remitente}\n\n"
            f"VOLANTA: {volanta}\nTÍTULO: {titulo}\n\nRESUMEN: {resumen}\n\n"
            f"Está cargado como BORRADOR en Wix (Blog → Borradores) con la foto de portada y el video.\n\n"
            f"➡️ Para PUBLICARLO en la web y mandar el reel a Facebook e Instagram, "
            f"mové el video «{video.name}» a la subcarpeta APROBADAS dentro de «videos notas actualidad»."
        )
        intro = (f"<h2 style='color:#e2620c'>Nota por revisar</h2>"
                 f"<p style='color:#888;font-size:13px'>{_hesc(volanta)} · enviado por {_hesc(remitente)}</p>"
                 f"<p style='font-size:19px'><b>{_hesc(titulo)}</b></p>"
                 f"<p>{_hesc(resumen)}</p>"
                 f"<p>Está como <b>borrador en Wix</b> con foto + video. Revisalo y:</p>" + aviso_mixto)
        _enviar_aviso(f"Nota por revisar: {titulo}", cuerpo,
                      html=_html_aviso(intro, video.name, reel_url, draft_id, hay=True))
        if es_corresponsal and not dry_run:
            from utils import editor_wa
            editor_wa.avisar_revision(nombre=video.name, tipo="video", titulo=titulo, resumen=resumen,
                                      quien=(ctx or {}).get("nombre", ""), reel_url=reel_url, draft_id=draft_id)
    elif corr_sin_web:
        cuerpo = (
            f"Llegó un video de corresponsal que NO pude desgrabar; uso la DESCRIPCIÓN que cargó el "
            f"vecino: «{titulo}»\n"
            f"Enviado por: {remitente}\n\n"
            f"TEXTO (descripción del vecino):\n{texto}\n\n"
            f"➡️ Al aprobar sale a Facebook, Instagram y YouTube con ese texto (SIN nota web). "
            f"Mové el video «{video.name}» a APROBADAS, o usá el botón «Aprobar y publicar»."
        )
        intro = (f"<h2 style='color:#e2620c'>Corresponsal sin desgrabar — sale con la descripción</h2>"
                 f"<p style='color:#888;font-size:13px'>enviado por {_hesc(remitente)}</p>"
                 f"<p style='font-size:19px'><b>{_hesc(titulo)}</b></p>"
                 f"<p style='white-space:pre-wrap'>{_hesc(texto)}</p>"
                 f"<p>No pude desgrabar el video, así que uso la descripción del vecino. Al aprobar "
                 f"sale a <b>Facebook, Instagram y YouTube</b> con ese texto (<b>sin nota web</b>):</p>" + aviso_mixto)
        _enviar_aviso(f"Corresponsal por revisar (sin desgrabar): {titulo}", cuerpo,
                      html=_html_aviso(intro, video.name, reel_url, draft_id, hay=True))
        if not dry_run:
            from utils import editor_wa
            editor_wa.avisar_revision(nombre=video.name, tipo="video", titulo=titulo, resumen=texto,
                                      quien=(ctx or {}).get("nombre", ""), reel_url=reel_url, draft_id=draft_id)
    else:
        cuerpo = (
            f"Llegó un video pero NO pude desgrabarlo: «{video.name}»\n"
            f"Enviado por: {remitente}\n\n"
            f"No encontré información suficiente (ni en el audio, ni en el texto en pantalla, ni en "
            f"subtítulos o adjuntos) para armar la nota. Por eso la NOTA WEB queda SUSPENDIDA.\n\n"
            f"➡️ Si querés que igual SALGA EL REEL (recortado a 1 minuto, sin texto) a Facebook e "
            f"Instagram, mové el video «{video.name}» a la subcarpeta APROBADAS.\n"
            f"➡️ Si no, borralo. (Tip: podés re-subirlo en una subcarpeta con un .txt o fotos de "
            f"contexto para que pueda armar la nota.)"
        )
        intro = (f"<h2 style='color:#e2620c'>Video sin desgrabar</h2>"
                 f"<p>No pude armar la nota de «{_hesc(video.name)}» (no había info suficiente). "
                 f"La <b>nota web queda suspendida</b>.</p>"
                 f"<p>Si querés que igual salga <b>solo el reel</b> (1 min, sin texto):</p>")
        _enviar_aviso(f"Video sin desgrabar: {video.name}", cuerpo,
                      html=_html_aviso(intro, video.name, reel_url, "", hay=False))
    try:  # cola/panel: trabajo CERRADO OK
        from utils import trabajos
        trabajos.terminar(video.name, ok=True)
    except Exception:  # noqa: BLE001
        pass
    logger.info("=== Desgrabar video: fin ===")


def _resumen_reel(titulo: str, texto: str, resumen: str, lugar: str = "") -> str:
    """Bajada que va como descripción del REEL en IG/FB.

    Si el texto se pasa del largo que rinde en una descripción de reel (el corresponsal escribió
    largo), se arma un RESUMEN SEO —palabras clave adelante, que es lo que se ve antes del
    «… más»— en vez de cortar el texto a lo bruto. Si el texto entra, va como está.
    Tope configurable con `REEL_RESUMEN_MAX_CHARS` (default 300 caracteres)."""
    try:
        tope = max(120, int(get("REEL_RESUMEN_MAX_CHARS") or 300))
    except (TypeError, ValueError):
        tope = 300
    base = " ".join((texto or "").split()).strip()
    actual = " ".join((resumen or "").split()).strip()
    if not base or len(base) <= tope:
        return actual or base  # entra entero: no hay nada que resumir
    try:
        from utils import gemini
        seo = gemini.resumen_seo(titulo, base, max_chars=tope, lugar=lugar)
        if seo:
            logger.info(f"Descripción del reel: resumen SEO ({len(base)} → {len(seo)} chars).")
            return seo
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar el resumen SEO del reel ({e}); uso el resumen normal.")
    return actual or base[:tope]


def run_watchdog(dry_run: bool = False) -> None:
    """VIGÍA de la cola (Bloque B): revisa el registro de trabajos y AVISA POR MAIL lo que quedó
    trabado o falló.

    Un trabajo queda `en_proceso` cuando la corrida arrancó pero murió sin cerrarlo (timeout,
    cuota, un hipo de red). Antes eso no se veía en ningún lado: el video quedaba sin procesar y
    nadie se enteraba. El vigía lo saca a la luz. NO reprocesa: de eso ya se encarga el ESCANEO
    (`--transcribe-video` sin --file), que recorre todos los pendientes del ledger.

    Se agenda cada 30-60 min. Si Supabase no está configurado, no hace nada (y lo dice)."""
    from utils import trabajos
    logger.info("=== Vigía de trabajos ===")
    if not trabajos.activo():
        logger.info("Sin SUPABASE_URL/SUPABASE_SERVICE_KEY: el vigía no tiene dónde mirar.")
        return
    minutos = 30
    try:
        minutos = max(10, int(get("WATCHDOG_MINUTOS") or 30))
    except (TypeError, ValueError):
        pass
    pendientes = trabajos.trabados(minutos)
    resumen = trabajos.resumen_hoy()
    logger.info(f"Últimas 24 h: {resumen or 'sin datos'} · trabados/fallados: {len(pendientes)}")
    if not pendientes:
        logger.info("Nada trabado. Todo en orden.")
        return
    lineas = [f"Hay {len(pendientes)} trabajo(s) del desgrabador que NO terminaron bien.", ""]
    for t in pendientes[:25]:
        estado = "TRABADO (arrancó y no cerró)" if t.get("estado") == "en_proceso" else "FALLÓ"
        lineas.append(f"- {t.get('clave')}  [{t.get('tipo')}]:  {estado}, "
                      f"{t.get('intentos')} intento(s)")
        if t.get("detalle"):
            lineas.append(f"    {str(t['detalle'])[:200]}")
    lineas += ["", "Qué hacer: en general se recuperan solos en el próximo escaneo. Si alguno insiste,",
               "volvé a subir el video con OTRO nombre de carpeta (el sistema deduplica por nombre).",
               "", f"Resumen de las últimas 24 h: {resumen or 'sin datos'}"]
    cuerpo = "\n".join(lineas)
    if dry_run:
        logger.info("[dry-run] Avisaría por mail:\n" + cuerpo)
        return
    _enviar_aviso(f"⚠️ Desgrabador: {len(pendientes)} trabajo(s) sin terminar", cuerpo)
    logger.info("Aviso del vigía enviado.")


# ── ETAPA 2: publicar (al aprobar) ────────────────────────────────────────────
def _caption(titulo: str, resumen: str) -> str:
    """Caption del reel para TODAS las redes (IG, FB, TikTok, YouTube): título + bajada EN
    PÁRRAFOS + el link a la web BIEN ESCRITO (con la Ñ) + máximo 5 hashtags, los 3 fijos primero."""
    cuerpo = "\n\n".join(x for x in ((titulo or "").strip(), (resumen or "").strip()) if x)
    return _descripcion_social(cuerpo)


def _solo_5_hashtags(texto: str) -> str:
    """Recorta el caption para IG/FB: deja el texto hasta el 5º hashtag inclusive y borra TODO lo
    que venga después (pedido del usuario 2026-08-06). Si hay menos de 5 hashtags, lo deja igual."""
    if not texto:
        return texto
    ms = list(re.finditer(r"#[0-9A-Za-zñÑáéíóúÁÉÍÓÚ_]+", texto))
    if len(ms) < 5:
        return texto.rstrip()
    return texto[:ms[4].end()].rstrip()


# Tope de la descripción de INSTAGRAM. Es el más chico de las redes donde va el reel
# (Facebook admite 63.206), así que es el que manda para el caption compartido.
IG_MAX_CAPTION = 2200


def _cortar_prolijo(texto: str, tope: int) -> str:
    """Último recurso: recorta a `tope` cerrando por ORACIÓN, y si no da, por PALABRA.

    Nunca parte una palabra al medio. Sirve de red cuando no hay Gemini a mano."""
    texto = (texto or "").strip()
    if len(texto) <= tope:
        return texto
    corte = texto[:tope]
    fin = max(corte.rfind(". "), corte.rfind("! "), corte.rfind("? "))
    if fin > tope * 0.5:                       # hay una oración entera: cerramos ahí
        return corte[:fin + 1].rstrip()
    espacio = corte.rfind(" ")
    return (corte[:espacio] if espacio > 0 else corte).rstrip(" ,.;:-—") + "…"


def _partir_cola(texto: str) -> tuple:
    """Separa el CUERPO de la COLA (el link a la web y los hashtags).

    La cola no se resume nunca: es lo que lleva a la gente a la nota y lo que la hace
    aparecer en las búsquedas. Se resume solo el cuerpo."""
    i = texto.rfind("📲")
    if i == -1:
        m = re.search(r"\n+#[^\n]*$", texto)
        i = m.start() if m else -1
    if i <= 0:
        return texto, ""
    return texto[:i].rstrip(), texto[i:].strip()


def _caption_ig(caption: str, titulo: str = "", lugar: str = "") -> str:
    """Deja el caption dentro del tope de Instagram RESUMIENDO, no cortando.

    POR QUÉ (2026-09-18): cuando el corresponsal escribe largo, el caption se pasaba de los
    2.200 caracteres de Instagram y era la propia API la que lo cortaba —en seco, a mitad de
    palabra— y de paso se llevaba puestos el link a la web y los hashtags, que van al final.
    Quedaba publicado algo como «…y el intendente anunció que la ob».

    Acá, si no entra, se RESUME el cuerpo con el mismo resumidor SEO que ya se usa para la
    descripción del reel, y la cola (link + hashtags) se conserva entera.

    ⚠️ Solo llama a Gemini si el texto NO entra. Si entra —que es lo habitual— no gasta nada.
    Y si Gemini falla, cae a un corte por oración: nunca deja de publicar."""
    limpio = (caption or "").strip()
    if len(limpio) <= IG_MAX_CAPTION:
        return limpio
    cuerpo, cola = _partir_cola(limpio)
    presupuesto = max(300, IG_MAX_CAPTION - len(cola) - 8)
    resumido = ""
    try:
        from utils import gemini
        resumido = gemini.resumen_seo(titulo, cuerpo, max_chars=presupuesto, lugar=lugar)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude resumir el caption para Instagram ({e}); lo corto por oración.")
    nuevo = (resumido or _cortar_prolijo(cuerpo, presupuesto)).strip()
    if len(nuevo) > presupuesto:               # Gemini a veces se pasa del tope pedido
        nuevo = _cortar_prolijo(nuevo, presupuesto)
    final = (nuevo + ("\n\n" + cola if cola else "")).strip()
    if len(final) > IG_MAX_CAPTION:            # cinturón y tiradores
        final = _cortar_prolijo(final, IG_MAX_CAPTION)
    logger.info(f"El caption tenía {len(limpio)} caracteres y en Instagram entran "
                f"{IG_MAX_CAPTION}: resumido a {len(final)} (la cola con el link y los "
                f"hashtags quedó entera).")
    return final


# ── Aviso al corresponsal cuando su nota se publica (SOLO-GRATIS) ──────────────
_WA_CANALES = {"wix": "nuestra web", "instagram": "Instagram", "facebook": "Facebook",
               "youtube": "YouTube", "tiktok": "TikTok"}
# Orden en que se le nombran las redes al corresponsal. Se listan SOLO las que quedaron en
# «ok»: TikTok, mientras la app no esté auditada, cae en BORRADORES y el reel todavía no es
# público — nombrarlo ahí sería prometerle al vecino algo que todavía no puede ver.
_WA_ORDEN = ("wix", "instagram", "facebook", "youtube", "tiktok")


def _normalizar_ar(numero: str) -> str:
    """Celular argentino: llega como 549+área+número (wa_id) y para RESPONDER va SIN el 9
    (54+área+número), igual que en el webhook (Meta lo entrega igual)."""
    n = re.sub(r"\D", "", numero or "")
    if n.startswith("549") and len(n) == 13:
        return "54" + n[3:]
    return n


def _publica_directo(celular: str) -> bool:
    """¿Lo que manda este número de WhatsApp se publica DIRECTO, sin el mail de revisión?
    (pedido del usuario 2026-10-03, para los números que él asigne).

    La lista va en el `.env` —`CORRESPONSALES_DIRECTO`, separados por coma— y NO en el código:
    el repositorio es público. Se comparan los últimos 10 dígitos (característica + número), así
    da igual si se anotó con 549, con 54, con 0 o sin nada."""
    propio = re.sub(r"\D", "", celular or "")[-10:]
    if len(propio) < 8:
        return False
    for n in (get("CORRESPONSALES_DIRECTO") or "").split(","):
        n = re.sub(r"\D", "", n)
        if n and n[-10:] == propio:
            return True
    return False


def _avisar_corresponsal_publicado(celular: str, canales_ok: list, links: dict | None = None) -> None:
    """Le avisa al corresponsal por WhatsApp que su nota se publicó, con los LINKS de cada red donde
    salió (web/Instagram/Facebook/YouTube). SOLO-GRATIS: manda un mensaje LIBRE; si la ventana de
    servicio de 24 h ya cerró, Meta lo rechaza (131047) SIN costo y se saltea. NUNCA usa plantillas
    pagas. Queda DORMIDO si falta WHATSAPP_TOKEN en el .env del publicador. Nunca rompe la publicación."""
    try:
        if not celular or not canales_ok:
            return
        token = (get("WHATSAPP_TOKEN") or "").strip()
        if not token:
            logger.info("[corresponsal] aviso de publicación OMITIDO: falta WHATSAPP_TOKEN en el .env "
                        "del publicador (cargalo + sincronizá ENV_FILE para activarlo).")
            return
        phone_id = (get("WHATSAPP_PHONE_NUMBER_ID") or "1192034310668098").strip()
        to = _normalizar_ar(str(celular))
        if not to:
            return
        lista = canales_ok[0] if len(canales_ok) == 1 else ", ".join(canales_ok[:-1]) + " y " + canales_ok[-1]
        body = ("¡Hola! 🎉 Tu envío al *Programa de Corresponsales* del Diario La Campaña - Radio del "
                f"Centro ya fue *publicado* en {lista}. ¡Gracias por colaborar!")
        links = links or {}
        renglones = [f"{et} {links[k]}" for k, et in
                     (("web", "🌐 Web:"), ("instagram", "📸 Instagram:"),
                      ("facebook", "👍 Facebook:"), ("youtube", "▶️ YouTube:")) if links.get(k)]
        if renglones:
            body += "\n\n📲 Podés verlo acá:\n" + "\n".join(renglones)
        r = requests.post(
            f"https://graph.facebook.com/v21.0/{phone_id}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": body}},
            timeout=20,
        )
        if r.status_code // 100 == 2:
            logger.info(f"[corresponsal] aviso de publicación enviado a {to} (gratis, ventana 24h abierta).")
        else:
            logger.info(f"[corresponsal] aviso NO enviado (probable ventana 24h cerrada, sin costo): "
                        f"HTTP {r.status_code} {r.text[:150]}")
    except Exception as e:
        logger.warning(f"[corresponsal] no se pudo intentar el aviso de publicación: {e}")


def _retry(fn, intentos: int = 3, espera: int = 5, etiqueta: str = "", salvo: tuple = ()):
    """Ejecuta `fn` con reintentos automáticos (backoff lineal). Re-lanza el último
    error si agota los intentos. Se usa para YouTube y Wix (red/cuota intermitente).

    `salvo`: tipos de error que NO se reintentan porque insistir no los arregla (un
    permiso que falta, un tope alcanzado). Con TikTok además es contraproducente: cada
    pedido rechazado suma a la señal de spam de la cuenta."""
    ultimo = None
    for i in range(max(1, intentos)):
        try:
            return fn()
        except salvo:                       # rechazo definitivo: no tiene sentido insistir
            raise
        except Exception as e:  # noqa: BLE001 — queremos reintentar ante cualquier fallo de red/API
            ultimo = e
            logger.warning(f"{etiqueta or 'tarea'}: intento {i + 1}/{intentos} falló: {e}")
            if i < intentos - 1:
                time.sleep(espera * (i + 1))
    raise ultimo


# Hashtags: los TRES primeros son fijos y van SIEMPRE en ese orden (pedido 2026-08-26);
# después entran los temáticos de la nota hasta completar 5 como MÁXIMO.
_HASHTAGS_FIJOS = ["#Chivilcoy", "#DiarioLaCampaña", "#RadioDelCentro"]
_MAX_HASHTAGS = 5
_HASHTAGS_LOCALES = _HASHTAGS_FIJOS  # compat con el código viejo


def _sitio_ok(texto: str) -> str:
    """Corrige el dominio del diario escrito MAL, en cualquier texto.

    La bajada la redacta Gemini y a veces escribe el dominio sin la Ñ («diariolacampana»,
    «diariolacampaa»), en punycode («xn--diariolacampaa-2nb»), mal codificado
    («diariolacampaÃ±a») o sin el `.ar`. La regla vive en `utils.branding` para que sea
    la MISMA en todo el sistema; acá solo se aplica."""
    from utils.branding import normalizar_sitio
    return normalizar_sitio(texto)


def _espacio_tras_punto(texto: str) -> str:
    """Mete el espacio que falta cuando la IA escribe «…jóvenes.Explica la importancia…».

    Sin ese espacio el separador de oraciones no encuentra dónde cortar y toda la descripción
    salía en UN SOLO BLOQUE. Solo actúa cuando después del punto viene una MAYÚSCULA, así no
    toca dominios (`diariolacampaña.com.ar`), decimales (`1.500`) ni siglas (`EE.UU.`)."""
    return re.sub(r"(?<=[a-záéíóúüñ0-9)\"»”])([.!?])(?=[A-ZÁÉÍÓÚÜÑ¿¡])", r"\1 ", texto or "")


def _en_parrafos(texto: str, oraciones_por_parrafo: int = 2) -> str:
    """Separa la bajada en PÁRRAFOS para que no salga un bloque de texto (pedido 2026-08-26).

    Si el texto ya viene con párrafos, se respetan. Si viene de corrido, se agrupa cada
    `oraciones_por_parrafo` oraciones. Vale para todas las redes (web, IG, FB, TikTok, YT)."""
    t = _espacio_tras_punto((texto or "").strip())
    if not t:
        return t
    salida = []
    # Se respetan los párrafos que ya venían, pero un párrafo LARGO igual se subdivide (si no,
    # el cuerpo entero quedaba en un solo bloque cuando el título ya traía su salto).
    for bloque in [b.strip() for b in t.split("\n\n") if b.strip()]:
        oraciones = re.split(r"(?<=[.!?])\s+", " ".join(bloque.split()))
        if len(oraciones) <= oraciones_por_parrafo:
            salida.append(bloque)
            continue
        salida += [" ".join(oraciones[i:i + oraciones_por_parrafo]).strip()
                   for i in range(0, len(oraciones), oraciones_por_parrafo)]
    return "\n\n".join(p for p in salida if p)


def _linea_hashtags(topicos=None) -> str:
    """Los 3 fijos (#Chivilcoy #DiarioLaCampaña #RadioDelCentro) + los temáticos que entren,
    hasta 5 en TOTAL. Sin repetidos (compara sin distinguir mayúsculas)."""
    finales = list(_HASHTAGS_FIJOS)
    vistos = {h.lower() for h in finales}
    for h in (topicos or []):
        if len(finales) >= _MAX_HASHTAGS:
            break
        h = (h or "").strip()
        if len(h) > 2 and h.lower() not in vistos:
            vistos.add(h.lower())
            finales.append(h)
    return " ".join(finales[:_MAX_HASHTAGS])


def _descripcion_social(bajada: str, topicos=None, *, suscripcion: bool = False,
                        sobrio: bool = False) -> str:
    """Descripción ÚNICA para todas las redes (web, IG, FB, TikTok, YouTube):
    bajada en PÁRRAFOS + el link a la web BIEN ESCRITO + máximo 5 hashtags.
    `sobrio=True` (fallecimientos, especificación v1.0): el link va sin emoji."""
    cuerpo = _en_parrafos(_sitio_ok(_quitar_hashtags(bajada)))
    partes = [cuerpo, ("" if sobrio else "📲 ") + f"Seguí leyendo la nota completa en {_site()}"]
    if suscripcion:
        partes.append("🔔 Suscribite al canal para más noticias de Chivilcoy y la región.")
    partes.append(_linea_hashtags(topicos))
    return "\n\n".join(p for p in partes if p)


def _quitar_hashtags(texto: str) -> str:
    """Saca la línea de hashtags que Gemini pudo dejar al final (para no duplicarla)."""
    return re.sub(r"\n?#[\wñÑáéíóúÁÉÍÓÚ]+(?:\s+#[\wñÑáéíóúÁÉÍÓÚ]+)*\s*$", "", texto or "").strip()


def _yt_enabled() -> bool:
    return (get("YT_SHORTS_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off")


def _tiktok_enabled() -> bool:
    """TikTok va PRENDIDO por defecto, pero solo si están cargadas las credenciales (así, en un
    entorno sin ellas, el reel igual sale al resto de las redes). `TIKTOK_ENABLED=0` lo apaga."""
    if (get("TIKTOK_ENABLED") or "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return bool(get("TIKTOK_CLIENT_KEY") and get("TIKTOK_CLIENT_SECRET"))


def _tope_borradores_tiktok() -> int:
    """Cuántos borradores por día se permite mandar antes de frenar (default 4).

    TikTok corta en 5; se frena en 4 para dejar un margen, porque nuestro conteo es un
    techo y no puede ver los que el usuario ya publicó desde la app. `TIKTOK_MAX_BORRADORES=0`
    apaga el freno.
    """
    try:
        return int(str(get("TIKTOK_MAX_BORRADORES") or "4").strip())
    except ValueError:
        return 4


def _borradores_tiktok_24h() -> int:
    """Cuántos reels se mandaron a los borradores de TikTok en las últimas 24 horas.

    TikTok no admite más de 5 sin publicar por cada 24 h (`spam_risk_too_many_pending_share`).
    OJO: es un TECHO, no el número exacto — no hay forma de saber por API cuáles ya publicó
    el usuario desde la app, y esos dejan de contar. Sirve para AVISAR, nunca para bloquear.
    """
    desde = time.time() - 24 * 3600
    n = 0
    for f in _leer_ledger():
        ec = f.get("estado_canales") or {}
        if not isinstance(ec, dict) or "borradores" not in str(ec.get("tiktok", "")):
            continue
        try:
            if datetime.fromisoformat(f.get("fecha_publicado") or "").timestamp() >= desde:
                n += 1
        except ValueError:
            pass
    return n


def _a_distribuidor(fila: dict, reel_url: str, titulo: str, descripcion: str, post_url: str,
                    yt_info: dict, local_reel=None) -> None:
    """Deja el reel en el buzón del distribuidor central (X y TikTok vía Buffer).

    No publica nada: el distribuidor decide cuándo y si entra en el cupo del día. Nunca corta
    la corrida (si falla, las demás redes ya salieron). Apagado: `DISTRIBUIDOR_BOT=0`.
    """
    if (get("DISTRIBUIDOR_BOT") or "1").strip().lower() in ("0", "false", "no", "off"):
        return
    if not (reel_url and local_reel):
        return
    try:
        import hashlib
        import shutil
        from distribuidor import buzon
        from utils.branding import link_nota
        cid = f"bot:{fila.get('file') or reel_url}"
        # Copia con nombre ÚNICO: el Release `reel-latest` pisa los assets que se llaman igual
        # (el 11/10 tres reels distintos se llamaron prev_corresponsal-2026-10-11-…mv.mp4), y
        # Buffer baja el video recién al publicar: con la URL compartida, X podía salir con el
        # texto de una nota y el video de otra.
        unico = Path(local_reel).with_name(f"dist_{hashlib.sha1(cid.encode()).hexdigest()[:16]}.mp4")
        shutil.copyfile(local_reel, unico)
        url_unica = upload_reel(unico)
        try:
            dur = float(duration_seconds(local_reel) or 0)
        except Exception:  # noqa: BLE001
            dur = 0.0
        buzon.dejar({
            "id": cid,
            "origen": "bot", "tipo": "video",
            "titulo": titulo or "", "descripcion": descripcion or "",
            "video_url": url_unica,
            "duracion_seg": round(dur, 1) if dur else None,
            "nota_url": link_nota(post_url) if post_url else "",
            "youtube_url": (yt_info or {}).get("short_url") or (yt_info or {}).get("url", ""),
            "prioridad": 7 if "corresponsal" in (fila.get("origen") or "").lower() else 8,
            "localidad": fila.get("corresponsal_lugar", "") or "Chivilcoy",
            "plataformas": ["x", "tiktok"],
        })
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[distribuidor] no se pudo dejar el reel en el buzón: {e}")


def _tiktok_via_buffer() -> bool:
    """TikTok sale por Buffer (distribuidor) → no se mandan borradores con la app propia,
    para no duplicar el mismo reel. `TIKTOK_VIA_BUFFER=1` lo prende (default apagado)."""
    return (get("TIKTOK_VIA_BUFFER") or "0").strip().lower() in ("1", "true", "si", "sí", "on")


def _publicar_tiktok(local_reel, caption: str, estado_canales: dict) -> dict:
    """Publica el reel en TikTok (Direct Post; si la app no tuviera el permiso, cae a
    borradores). Nunca corta la corrida: si falla, se anota en el panel y sigue."""
    if local_reel and _tiktok_via_buffer():
        estado_canales["tiktok"] = "vía Buffer (distribuidor)"
        logger.info("[tiktok] sale por Buffer (TIKTOK_VIA_BUFFER=1): sin borradores propios.")
        return {}
    if not (_tiktok_enabled() and local_reel):
        if local_reel and not _tiktok_enabled():
            logger.info("[tiktok] desactivado (TIKTOK_ENABLED=0 o sin credenciales).")
        return {}
    from platforms import tiktok
    # FRENO PROPIO: TikTok rechaza TODO al pasar de 5 borradores sin publicar en 24 h. Al
    # llegar al tope se intenta SOLO la publicación directa (si esa anduviera no se genera
    # un borrador nuevo, así que no hay problema); lo que no se hace es sumar otro borrador.
    tope = _tope_borradores_tiktok()
    pendientes = _borradores_tiktok_24h() if tope else 0
    sin_bandeja = bool(tope) and pendientes >= tope
    if sin_bandeja:
        logger.warning(f"[tiktok] ya hay {pendientes} borradores en 24 h (tope {tope}): "
                       "solo intento publicación directa, no mando otro borrador.")
    try:
        res = _retry(lambda: tiktok.publish(local_reel, caption, permitir_bandeja=not sin_bandeja),
                     etiqueta="[tiktok] publicar reel", salvo=(tiktok.TikTokBloqueado,))
        modo = (res or {}).get("modo", "")
        # Si quedó en borradores hay un MOTIVO (casi siempre: la auditoría sin aprobar).
        # Antes se perdía y el panel decía sólo "en borradores", sin explicar por qué.
        motivo = str((res or {}).get("error_directo", "")).replace("TikTok — ", "")
        estado_canales["tiktok"] = ("ok" if modo == "directo"
                                    else "en borradores" + (f" — {motivo[:160]}" if motivo else ""))
        logger.info(f"[tiktok] {'PUBLICADO' if modo == 'directo' else 'enviado a borradores'} "
                    f"(publish_id={(res or {}).get('publish_id', '')})")
        # En modo BORRADOR la API de TikTok NO acepta el texto (el caption se escribe en la app),
        # así que se manda por mail listo para copiar y pegar (pedido 2026-08-26). Cuando TikTok
        # apruebe la publicación directa esto deja de hacer falta: el texto va con el video.
        if modo != "directo" and caption:
            # TikTok no admite más de 5 borradores SIN PUBLICAR cada 24 h; al llegar al tope
            # deja de aceptar todo (pasó el 6 y el 7/9/2026). Por eso se avisa ANTES de que
            # corte. El número es un techo: los que ya publicaste desde la app no cuentan.
            pendientes = _borradores_tiktok_24h()
            alerta = ""
            if pendientes >= 4:
                alerta = (f"⚠️ OJO: ya van {pendientes} borradores en las últimas 24 horas y "
                          "TikTok no acepta más de 5 sin publicar. Publicá (o borrá) los que "
                          "tengas pendientes en la app, o los próximos reels van a ser "
                          "rechazados.\n\n")
            try:
                _enviar_aviso(
                    "📋 TikTok: el reel está en borradores — copiá esta descripción",
                    alerta +
                    "El reel ya está en los borradores de TikTok. TikTok no deja mandar el texto "
                    "junto con el borrador, así que copiá y pegá esta descripción al publicarlo "
                    "desde la app:\n\n"
                    "----------------------------------------\n"
                    f"{caption}\n"
                    "----------------------------------------\n\n"
                    "(Cuando aprueben la publicación directa, el texto va a salir solo.)")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[tiktok] no pude mandar la descripción por mail: {e}")
        return res or {}
    except tiktok.TikTokFrenado as e:
        # No es un fallo: lo frenamos a propósito. Se avisa con el texto listo por si se
        # quiere subir a mano, y el reel igual salió al resto de las redes.
        estado_canales["tiktok"] = f"frenado ({pendientes} borradores sin publicar)"
        logger.warning(f"[tiktok] FRENADO: {e}")
        try:
            _enviar_aviso(
                f"⏸️ TikTok frenado: tenés {pendientes} borradores sin publicar",
                f"No mandé este reel a TikTok a propósito.\n\n"
                f"TikTok no admite más de 5 borradores sin publicar cada 24 horas y ya van "
                f"{pendientes}. Si mandaba otro, TikTok iba a rechazarlo y encima le suma "
                f"señal de spam a la cuenta.\n\n"
                f"QUÉ HACER: entrá a la app de TikTok y publicá (o borrá) los borradores "
                f"pendientes. Con eso se destraba solo y los próximos reels vuelven a subir.\n\n"
                f"El reel igual se publicó en el resto de las redes. Si querés subir este a "
                f"mano, la descripción es:\n\n"
                f"----------------------------------------\n{caption}\n"
                f"----------------------------------------\n\n"
                f"(Cuando aprueben la publicación directa esto deja de pasar: las "
                f"publicaciones reales no cuentan como borradores.)")
        except Exception as e2:  # noqa: BLE001
            logger.warning(f"[tiktok] no pude avisar del freno por mail: {e2}")
        return {}
    except Exception as e:  # noqa: BLE001
        estado_canales["tiktok"] = f"falló: {e}"
        logger.error(f"[tiktok] FALLÓ tras reintentos: {e}")
        return {}


def _yt_creds():
    """Canal de YouTube al que van los Shorts del desgrabador del diario. `YT_SHORTS_CANAL=radio` →
    canal RADIO DEL CENTRO (token `YT_TOKEN_JSON`; su scope force-ssl permite subir); cualquier otro
    valor (default) → canal DIARIO LA CAMPAÑA. Devuelve las credenciales para pasarle a `upload_short`
    (None = default = Diario La Campaña)."""
    if (get("YT_SHORTS_CANAL") or "diario").strip().lower() == "radio":
        try:
            from platforms import youtube_api
            return youtube_api.radio_credentials()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[youtube] no pude cargar las credenciales de Radio del Centro ({e}); "
                         f"subo al canal por defecto.")
    return None


def _hashtag(palabra: str) -> str:
    """Convierte 'radio del centro' → '#RadioDelCentro' (sin acentos/espacios).
    Las SIGLAS se respetan tal cual: 'RCP' → '#RCP' (no '#Rcp')."""
    limpio = re.sub(r"[^0-9A-Za-zñÑáéíóúÁÉÍÓÚ ]+", "", palabra or "").strip()
    return "#" + "".join(p if (p.isupper() and len(p) > 1) else p.capitalize()
                         for p in limpio.split())


# ── Especificación editorial v1.0 para lo que llega por WhatsApp (pedido 2026-10-02) ──────
# Volanta «Localidad · Tema», titular de 6 a 12 palabras, bajada de 8 a 16 (va en la portada
# del reel de fotos) y una descripción de 150 a 220 palabras con 5 hashtags.
# `CORRESPONSAL_ESPEC_TEXTOS=0` vuelve a los textos de antes.
_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]


def _espec_textos_on() -> bool:
    return (get("CORRESPONSAL_ESPEC_TEXTOS") or "1").strip().lower() not in (
        "0", "no", "false", "off")


def _fecha_larga(iso: str = "") -> str:
    """«jueves 1 de octubre de 2026» de una fecha ISO (o de hoy si no hay)."""
    try:
        d = datetime.fromisoformat(str(iso)[:19]) if iso else datetime.now()
    except ValueError:
        d = datetime.now()
    return f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]} de {d.year}"


def _titulacion_espec(texto: str, titulo: str, volanta: str, lugar: str = "",
                      escrito: str = "", fecha: str = "") -> tuple[str, str, str]:
    """(volanta, titular, bajada) de la especificación para lo que llega por WhatsApp. Lo que
    Gemini no pudo dar bien queda como estaba (la bajada, vacía). La grafía la manda lo escrito."""
    if not _espec_textos_on() or not (texto or "").strip():
        return volanta, titulo, ""
    try:
        from utils import gemini
        t = gemini.titulacion_corresponsal(texto, titulo, lugar=lugar, escrito=escrito,
                                           fecha=fecha)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar la titulación de la especificación ({e}).")
        return volanta, titulo, ""
    v, ti, b = t.get("volanta") or volanta, t.get("titulo") or titulo, t.get("bajada") or ""
    if (escrito or "").strip():
        from utils import grafia
        c = grafia.corregir_campos({"volanta": v, "titular": ti, "bajada": b}, escrito)
        v, ti, b = c["volanta"], c["titular"], c["bajada"]
    return v, ti, b


def _descripcion_espec(fila: dict, titulo: str, texto: str) -> dict:
    """La descripción de la especificación (`gemini.descripcion_corresponsal`): `{texto,
    hashtags, tema}`, o `{}` si no corresponde o Gemini no pudo (va la de siempre)."""
    if not _espec_textos_on() or not fila.get("hay_noticia", True):
        return {}
    try:
        from utils import gemini
        return gemini.descripcion_corresponsal(
            titulo, fila.get("escrito", ""), texto, lugar=fila.get("corresponsal_lugar", ""),
            fecha=_fecha_larga(fila.get("fecha_recibido", "")))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar la descripción de la especificación ({e}).")
        return {}


def _descripcion_redes(fila: dict, titulo: str, texto: str, max_chars: int) -> str:
    """Descripción del posteo de un VIDEO desgrabado (pedido del usuario 2026-09-26): la base
    es lo que ESCRIBIÓ quien lo mandó (`fila["escrito"]`) y la desgrabación —el cuerpo de la
    nota— queda solo como contexto, sin citas textuales del audio (`gemini.descripcion_redes`).

    "" cuando no corresponde —no hay nota, o es un corresponsal sin audio, donde el texto YA es
    lo que escribió el vecino— o si Gemini no pudo: ahí quien llama usa lo de siempre."""
    if not fila.get("hay_noticia", True) or fila.get("sin_web"):
        return ""
    try:
        from utils import gemini
        return gemini.descripcion_redes(titulo, fila.get("escrito", ""), texto,
                                        lugar=fila.get("corresponsal_lugar", ""),
                                        max_chars=max_chars)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar la descripción del video ({e}); va la de siempre.")
        return ""


def _youtube_meta(volanta: str, titulo: str, resumen: str, texto: str,
                  bajada: str = "") -> dict:
    """Arma título + descripción (formato periodístico, SEO local) + tags + hashtags del
    Short, REUTILIZANDO la lógica SEO de Gemini (`seo_youtube`). Si Gemini falla, cae a un
    armado determinístico con los datos de la nota. Nunca tira excepción.
    `bajada`, si viene, es el cuerpo de la descripción (`_descripcion_redes`) en vez del SEO."""
    site = _site()
    seo = {}
    try:
        from utils import gemini
        cuerpo_ctx = (resumen + ("\n\n" + texto if texto else "")).strip()
        seo = gemini.seo_youtube(titulo, cuerpo_ctx) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[youtube] SEO con Gemini falló ({e}); uso los datos de la nota.")

    yt_titulo = (seo.get("titulo") or (f"{volanta}: {titulo}" if volanta else titulo) or titulo)[:100]

    # Hashtags: locales fijos + los temáticos que sugirió Gemini (de sus tags).
    tags = [t for t in (seo.get("tags") or []) if t]
    topicos = []
    for t in tags:
        h = _hashtag(t)
        if len(h) > 2 and h.lower() not in (x.lower() for x in _HASHTAGS_LOCALES + topicos):
            topicos.append(h)
    linea_hashtags = _linea_hashtags(topicos)  # 3 fijos + temáticos, máx 5

    # Descripción periodística: bajada EN PÁRRAFOS + link BIEN ESCRITO + CTA + máx 5 hashtags.
    bajada = (bajada or seo.get("descripcion") or resumen or titulo).strip()
    descripcion = _descripcion_social(bajada, topicos, suscripcion=True)

    # Tags de YouTube (campo Tags): los de Gemini + locales, sin '#', deduplicados.
    base_tags = ["chivilcoy", "noticias chivilcoy", "diario la campaña", "radio del centro", "actualidad"]
    final_tags, vistos = [], set()
    for t in (tags + base_tags):
        k = t.strip().lower()
        if k and k not in vistos:
            vistos.add(k)
            final_tags.append(t.strip())
    return {
        "titulo": yt_titulo,
        "descripcion": descripcion,
        "tags": final_tags[:15],
        "hashtags": linea_hashtags,
        "category_id": (get("YT_SHORTS_CATEGORY") or "25").strip(),
    }


def _meta_corresponsal(volanta: str, titulo: str, resumen: str, texto: str,
                       cuerpo: str = "", topicos=None, sobrio: bool = False) -> dict:
    """Como `_youtube_meta` pero SIN reescribir el cuerpo: la descripción es el TEXTO del vecino (ya
    corregido, MISMO contenido y largo) + CTA + hashtags, y el título es el que quedó (fiel), no el
    SEO. Respeta el pedido de NO editar/acortar/extender la info del corresponsal (2026-08-09).
    Reusa `_youtube_meta` solo para los hashtags/tags (metadata, no editan la info)."""
    m = _youtube_meta(volanta, titulo, resumen, texto)
    # `cuerpo` (si viene) es la descripción armada sobre lo que ESCRIBIÓ el vecino, con el audio
    # solo como contexto (2026-09-26). Sin él, el texto de siempre.
    cuerpo = (cuerpo or texto or resumen or titulo).strip()
    m["titulo"] = (titulo or m.get("titulo") or "")[:100]
    # Mismo formato que el resto: párrafos + link BIEN ESCRITO + máx 5 hashtags. El CUERPO no se
    # reescribe (es el texto del vecino ya corregido): solo se le separan los párrafos.
    # Hashtags: los 3 fijos + 2 temáticos (especificación v1.0: exactamente cinco). Primero los
    # que eligió la descripción; si faltan, los del SEO del Short.
    seo = (m.get("hashtags") or "").split()[len(_HASHTAGS_FIJOS):]
    m["descripcion"] = _descripcion_social(cuerpo, list(topicos or []) + seo, sobrio=sobrio)
    return m


def _norm_txt(s: str) -> str:
    """Normaliza para comparar textos ignorando espacios/saltos y mayúsculas."""
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def _sincronizar_correccion(draft_id: str, volanta: str, titulo: str, texto: str,
                            resumen: str) -> tuple[str, str, str, str]:
    """Re-lee el borrador de Wix y, si el texto se CORRIGIÓ después de crearlo (botón «Corregir
    texto» o edición a mano en Wix), devuelve (volanta, titulo, texto, resumen) ACTUALIZADOS para
    que FB/IG/YouTube salgan igual que la web. Si no cambió o no se puede leer, devuelve los
    valores del ledger tal cual (sin regresión). El `resumen` (bajada) solo se regenera si cambió
    el CUERPO (no si solo se tocó el título).

    Antes la corrección vivía solo en el borrador: la web salía corregida (publica el borrador)
    pero las redes usaban el texto viejo del ledger de la etapa 1."""
    try:
        d = wix.leer_borrador_texto(draft_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude releer el borrador {draft_id} para sincronizar la corrección: {e}")
        return volanta, titulo, texto, resumen

    cuerpo = (d.get("texto") or "").strip()
    dtitle = (d.get("title") or "").strip()
    if not cuerpo:
        return volanta, titulo, texto, resumen

    esperado_cuerpo = (titulo + ("\n\n" + texto if texto else "")).strip()
    esperado_title = (f"{volanta} — {titulo}" if volanta else titulo).strip()
    cuerpo_cambio = _norm_txt(cuerpo) != _norm_txt(esperado_cuerpo)
    titulo_cambio = bool(dtitle) and _norm_txt(dtitle) != _norm_txt(esperado_title)
    if not cuerpo_cambio and not titulo_cambio:
        return volanta, titulo, texto, resumen  # sin corrección → nada que hacer

    logger.info(f"El borrador {draft_id} está corregido; sincronizo las redes con esa versión "
                f"(cuerpo_cambió={cuerpo_cambio}, título_cambió={titulo_cambio}).")

    partes = [p.strip() for p in cuerpo.split("\n\n") if p.strip()]
    # Volanta + titular: del título del post ("volanta — titular"); si no vino el título en la
    # respuesta, uso el 1er párrafo del cuerpo como titular y conservo la volanta del ledger.
    if dtitle:
        if " — " in dtitle:
            nueva_volanta, nuevo_titulo = (x.strip() for x in dtitle.split(" — ", 1))
        else:
            nueva_volanta, nuevo_titulo = "", dtitle
    else:
        nueva_volanta, nuevo_titulo = volanta, (partes[0] if partes else titulo)

    # El cuerpo del borrador arranca con el titular repetido como 1er párrafo (así se creó en la
    # etapa 1): lo saco si coincide con el titular NUEVO o el VIEJO —cubre el caso de corregir solo
    # el título—, para no duplicarlo en el caption/descripción que va a las redes. Si no coincide
    # (el usuario borró esa línea), dejo el cuerpo entero.
    if partes and _norm_txt(partes[0]) in (_norm_txt(nuevo_titulo), _norm_txt(titulo)):
        nuevo_texto = "\n\n".join(partes[1:])
    else:
        nuevo_texto = "\n\n".join(partes)

    nuevo_resumen = resumen
    if cuerpo_cambio:
        try:
            from carrusel_notas import _resumen_caption
            base = (nuevo_texto or nuevo_titulo).split("\n\n")[0]
            nuevo_resumen = _resumen_caption(base, max_chars=280) or resumen
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No pude regenerar el resumen corregido ({e}); uso el del ledger.")
            nuevo_resumen = resumen

    return nueva_volanta, nuevo_titulo, nuevo_texto, nuevo_resumen


def run_publish_video(file: str = "", dry_run: bool = False) -> None:
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PUBLICACIÓN REAL"
    logger.info(f"=== Publicar video aprobado [{modo}] — file='{file}' ===")

    rows = _leer_ledger()
    fila = _buscar_fila(rows, file) if file else None
    if fila is None and file:
        # DECLARACIÓN con video (2026-10-10): la fila es de la CARPETA. Si alguien la movió a mano a
        # APROBADAS, el disparador manda el video: se publica por la carpeta (y no el último
        # borrador pendiente, que sería otra nota).
        v = _find_video(file)
        # `_find_video` cae al video más nuevo si no encuentra el nombre: solo vale si es ESE.
        de_carpeta = _buscar_fila(rows, v.parent.name) if (v and v.name == file) else None
        if de_carpeta and de_carpeta.get("decl"):
            logger.info(f"«{file}» es el video de la declaración «{v.parent.name}»: se publica por la carpeta.")
            _corresponsal_foto_publish(de_carpeta, dry_run)
            return
    if fila is None:
        pendientes = [r for r in rows if r.get("estado") in ("borrador", "solo_reel")]
        fila = pendientes[-1] if pendientes else None
    if fila is None:
        logger.error(f"No hay nada pendiente para '{file}'. Nada que publicar.")
        return
    if fila.get("estado") in ("publicado", "publicado_solo_reel"):
        logger.info(f"El video '{fila['file']}' ya estaba publicado. Nada que hacer.")
        return

    hay = fila.get("hay_noticia", True)
    draft_id = fila.get("draft_id")
    reel_url = fila.get("reel_url")
    volanta = fila.get("volanta", "")
    titulo = fila.get("titulo", "")
    resumen = fila.get("resumen", "")
    texto = fila.get("texto", "")

    # Corrección de texto: si la nota se corrigió en el borrador de Wix (botón «Corregir texto»
    # o edición a mano) DESPUÉS de la etapa 1, esa versión vive solo en el borrador. La web sale
    # corregida (publica el borrador) pero las redes usaban el texto viejo del ledger → sincronizamos
    # volanta/título/texto/resumen para que FB/IG/YouTube salgan con la versión corregida.
    if hay and draft_id:
        volanta, titulo, texto, resumen = _sincronizar_correccion(
            draft_id, volanta, titulo, texto, resumen)

    caption = _caption(titulo, resumen) if hay else ""

    # Corresponsales: SIN firma. El caption es el TEXTO del vecino (ya corregido, NO reescrito) +
    # hashtags; en IG/FB recortado a los primeros 5 hashtags, en YouTube el texto completo. Los
    # videos del diario (no corresponsal) sí usan la bajada SEO. Nunca tira excepción.
    es_corr = "corresponsal" in (fila.get("origen", "") or "").lower()
    # La descripción parte de lo que ESCRIBIÓ quien mandó el video; la desgrabación es solo
    # contexto y no se copian frases del audio (pedido 2026-09-26). Corresponsal: el texto
    # completo, como siempre; video del diario: una bajada corta, como siempre.
    espec = _descripcion_espec(fila, titulo, texto) if (hay and es_corr) else {}
    desc = espec.get("texto") or (
        _descripcion_redes(fila, titulo, texto, 1200 if es_corr else 450) if hay else "")
    if hay and es_corr:
        meta = _meta_corresponsal(volanta, titulo, resumen, texto, cuerpo=desc,
                                  topicos=espec.get("hashtags"),
                                  sobrio=espec.get("tema") == "fallecimiento")
    elif hay and _yt_enabled():
        meta = _youtube_meta(volanta, titulo, resumen, texto, bajada=desc)
    else:
        meta = {}
    yt_desc = meta.get("descripcion", "")
    if hay and es_corr:
        caption = yt_desc  # IG/FB parten de la descripción SEO (sin firma)
    elif hay and desc:
        caption = _caption(titulo, desc)
    # 28/11/2026: la pregunta para comentar al final de los VIDEOS PROPIOS (antes de los hashtags, que Instagram
    # recorta); en un fallecimiento o algo triste no va (utils/pregunta_final.py). PREGUNTA_FINAL=0 la apaga.
    if hay and caption:
        from utils import pregunta_final as PF
        caption = PF.agregar(caption, titulo, texto)
    # IG/FB: nada de texto tras los primeros 5 hashtags (en YouTube va la descripción completa).
    caption = _solo_5_hashtags(caption)
    # Y si aun así se pasa de lo que entra en Instagram, se resume (no se corta al medio).
    caption = _caption_ig(caption, titulo, fila.get("corresponsal_lugar", ""))

    if dry_run:
        logger.info(f"[dry-run] hay_noticia={hay}. Publicaría reel={reel_url} + draft={draft_id or '—'}\n"
                    f"Caption FB/IG:\n{caption or '(sin texto)'}\n"
                    f"YouTube Short: {'(omitido)' if not (hay and _yt_enabled()) else meta.get('titulo')}\n"
                    f"Descripción YT:\n{yt_desc or '(omitida)'}")
        return

    plats = _platforms()
    # Estado de publicación por canal (el «panel» que pide el flujo: IG/FB/YouTube/Wix).
    estado_canales = {"instagram": "omitido", "facebook": "omitido",
                      "youtube": "omitido", "tiktok": "omitido", "wix": "omitido"}

    # Bajamos el reel UNA sola vez (lo reusan Facebook y YouTube).
    local_reel = None
    if reel_url:
        try:
            WORK_DIR.mkdir(exist_ok=True)
            local_reel = _descargar(reel_url, WORK_DIR / "reel_pub.mp4")
        except Exception as e:
            logger.error(f"No se pudo bajar el reel ({reel_url}): {e}")

    # 1) Instagram (reel remoto). Guardamos el media_id para las métricas del ranking.
    ig_media_id = fb_video_id = ""
    if "instagram" in plats and reel_url:
        res_ig = None
        if es_corr:
            # Video + fotos: carrusel cruzado (07/11/2026). Si falla, el reel de siempre.
            try:
                tema_c = _tema_carrusel(rows, fila)
                res_ig = _publicar_carrusel_mixto(_find_video(file), caption, volanta, titulo, texto,
                                                  fila.get("bajada_reel") or resumen, tema_c)
                if res_ig:
                    ig_media_id = (res_ig or {}).get("id", "")
                    estado_canales["instagram"] = "ok"
                    fila["ig_formato"] = "carrusel_mixto"
                    fila["tema_carrusel"] = tema_c
            except Exception as e:  # noqa: BLE001
                res_ig = None
                logger.error(f"[instagram] el carrusel cruzado falló ({e}); publico el reel.")
        if not res_ig:
            try:
                res_ig = instagram.publish_reel(reel_url, caption)
                ig_media_id = (res_ig or {}).get("id", "")
                estado_canales["instagram"] = "ok"
                logger.info(f"[instagram] reel OK (id={ig_media_id})")
            except Exception as e:
                estado_canales["instagram"] = f"falló: {e}"
                logger.error(f"[instagram] reel FALLÓ: {e}")

    # 3) YouTube Shorts (mismo archivo vertical) — solo si hay noticia (necesita SEO).
    yt_info = {}
    if hay and _yt_enabled() and local_reel:
        try:
            from platforms import youtube_api
            privacy = (get("YT_SHORTS_PRIVACY") or "public").strip()
            yt_info = _retry(
                lambda: youtube_api.upload_short(
                    local_reel, meta["titulo"], yt_desc,
                    tags=meta["tags"], category_id=meta["category_id"], privacy=privacy,
                creds=_yt_creds()),
                etiqueta="[youtube] subir Short")
            estado_canales["youtube"] = "ok"
            logger.info(f"[youtube] Short OK: {yt_info.get('short_url')}")
        except Exception as e:
            estado_canales["youtube"] = f"falló: {e}"
            logger.error(f"[youtube] Short FALLÓ tras reintentos: {e}")
    elif hay and not _yt_enabled():
        logger.info("[youtube] desactivado (YT_SHORTS_ENABLED=0).")

    # 3.5) TikTok (mismo archivo vertical): publicación DIRECTA en el perfil.
    # El `publish_id` se guarda en el ledger: con Direct Post habilitado (2026-08-31) TikTok
    # pasa a ser una publicación real y entra al ranking mensual, que necesita ese id para
    # buscarle las métricas. En modo borrador no hay nada que medir y queda vacío.
    res_tt = _publicar_tiktok(local_reel, caption, estado_canales)
    if (res_tt or {}).get("publish_id"):
        # Se guarda también el de los BORRADORES: sin él no hay manera de saber después
        # cuáles quedaron pendientes en TikTok (el ranking sólo mira los de modo directo).
        fila["tiktok_publish_id"] = res_tt["publish_id"]
        fila["tiktok_modo"] = res_tt.get("modo", "")

    # 4) Nota web: embeber el YouTube (si salió) y PUBLICAR (al final del flujo). `sin_web` (corresponsal
    # sin desgrabar) tiene borrador SOLO para editar/borrar el texto → NO se publica en la web.
    post_url = ""
    if hay and draft_id and not fila.get("sin_web"):
        if yt_info.get("url"):
            try:
                _retry(lambda: wix.insertar_video_youtube(draft_id, yt_info["url"]),
                       etiqueta="[wix] embeber YouTube")
            except Exception as e:
                logger.error(f"[wix] no se pudo embeber el YouTube (la nota igual sale con el "
                             f"video nativo): {e}")
        try:
            res = _retry(lambda: wix.publicar_borrador(draft_id), etiqueta="[wix] publicar")
            post_url = res.get("url", "")
            estado_canales["wix"] = "ok"
            logger.info(f"[wix] nota publicada: {post_url}")
        except Exception as e:
            estado_canales["wix"] = f"falló: {e}"
            logger.error(f"[wix] no se pudo publicar el borrador: {e}")
    else:
        logger.info("Sin desgrabación: la nota web queda SUSPENDIDA, sale solo el reel (sin texto).")

    # 4.5) Facebook DESPUÉS de la nota web: así el texto lleva el link de la nota, que antes de
    # publicarla no existe (pedido 2026-10-04; hasta entonces iba segundo, con el dominio pelado).
    if "facebook" in plats and local_reel:
        try:
            res_fb = facebook.publish_video(_caption_fb(caption, post_url), local_reel)
            fb_video_id = (res_fb or {}).get("id", "")
            estado_canales["facebook"] = "ok"
            logger.info(f"[facebook] video OK (id={fb_video_id})")
        except Exception as e:
            estado_canales["facebook"] = f"falló: {e}"
            logger.error(f"[facebook] video FALLÓ: {e}")

    # 5) Historias de IG y FB con el mismo reel (al final: no demoran la nota web).
    _publicar_historias(reel_url, local_reel, plats, estado_canales, fila)

    # Registro: estado + datos del Short (URL, ID, fecha, título; métricas a futuro).
    fila.update({
        "estado": "publicado" if hay else "publicado_solo_reel",
        "fecha_publicado": datetime.now().isoformat(timespec="seconds"),
        "post_url": post_url,
        "estado_canales": estado_canales,
        "ig_media_id": ig_media_id or fila.get("ig_media_id", ""),
        "fb_video_id": fb_video_id or fila.get("fb_video_id", ""),
        # Texto que realmente salió (ya sincronizado si se corrigió el borrador).
        "volanta": volanta, "titulo": titulo, "resumen": resumen, "texto": texto,
    })
    if yt_info:
        fila.update({
            "yt_video_id": yt_info.get("id", ""),
            "yt_url": yt_info.get("short_url") or yt_info.get("url", ""),
            "yt_watch_url": yt_info.get("watch_url", ""),
            "yt_titulo": titulo,
            "yt_privacy": yt_info.get("privacy", ""),
            "fecha_youtube": datetime.now().isoformat(timespec="seconds"),
            "yt_metrics": fila.get("yt_metrics", {}),  # se completan luego (--videos-report)
        })
    _guardar_ledger(rows)
    _a_distribuidor(fila, reel_url, titulo, desc or resumen, post_url, yt_info, local_reel)

    # Los links de cada red donde salió: para el aviso final al editor y al corresponsal.
    links = _links_publicados(estado_canales, post_url, ig_media_id, fb_video_id, yt_info)

    # Aviso de estado por canal (el «panel» de publicación).
    _avisar_estado(fila, estado_canales, post_url, yt_info, links=links)

    # Corresponsal: avisarle por WhatsApp que su nota se publicó, con los LINKS de cada red donde
    # salió ok (web/IG/FB/YouTube). SOLO-GRATIS (ver el helper).
    if es_corr:
        canales = [_WA_CANALES[k] for k in _WA_ORDEN if estado_canales.get(k) == "ok"]
        _avisar_corresponsal_publicado(fila.get("corresponsal_celular", ""), canales, links)

    algun_ok = any(v == "ok" for v in estado_canales.values())
    if algun_ok:
        logger.info(f"Publicado y registrado. Estado por canal: {estado_canales}")
    else:
        logger.error("No se pudo publicar en ningún canal — revisar credenciales.")
    logger.info("=== Publicar video aprobado: fin ===")


def _placa_datos(carpeta: Path):
    """(docx, fotos, volanta, titular, resumen, texto, title, body) de una carpeta foto-nota."""
    from carrusel_notas import _resumen_caption
    docx = next((p for p in sorted(carpeta.iterdir())
                 if p.is_file() and p.suffix.lower() in (".docx", ".txt")), None)
    fotos = [p for p in sorted(carpeta.iterdir()) if p.is_file() and p.suffix.lower() in IMG_EXTS]
    if not docx or not fotos:
        return None
    volanta, titular, cuerpo = _parse_word(docx)
    if not titular:
        return None
    if not _es_titular(titular):
        # El Word no traía título: su primer párrafo ES texto (típico parte policial pegado
        # tal cual). Se deduce el titular del documento COMPLETO y ese párrafo baja al
        # cuerpo, que es su lugar — antes quedaba de «título» y el cuerpo, vacío.
        nuevo = _asegurar_titulo("", "\n\n".join([titular, *cuerpo]), volanta=volanta)
        if nuevo and nuevo != titular:
            cuerpo = [titular, *cuerpo]
            titular = nuevo
    resumen = _resumen_caption(cuerpo[0], max_chars=280) if cuerpo else titular
    texto = "\n\n".join(cuerpo)
    title = f"{volanta} — {titular}" if volanta else titular
    body = titular + ("\n\n" + texto if texto else "")
    return docx, fotos, volanta, titular, resumen, texto, title, body


def _declaracion_ia(audio: Path, video: Path | None, fotos: list, desc: str, ctx: dict) -> dict | None:
    """Transcribe el audio de una DECLARACIÓN y redacta nota, nombre, cargo y frases (ver
    `gemini.declaracion`). None si no se pudo o si la IA dice que no es una declaración: el envío
    sigue por el camino de siempre."""
    from utils import gemini
    import declaracion
    try:
        dur = float(duration_seconds(audio) or 0)
        ref = fotos[0] if fotos else frame_at(video, 1.0, WORK_DIR / f"decl_ref_{_slug(audio.stem)}.jpg")
        d = gemini.declaracion(audio, dur, relato=desc, habla=ctx.get("habla", ""), foto=ref,
                               max_seg=declaracion.MAX_SEG)
    except Exception as e:  # noqa: BLE001
        logger.error(f"No pude transcribir o redactar la declaración ({e}); sigue sin el audio.")
        return None
    if not d.get("hay_declaracion"):
        logger.warning(f"La IA dice que el audio no es una declaración ({d.get('motivo', '')}); "
                       f"sigue sin el audio.")
        return None
    visual = video or fotos[0]
    return {"audio": audio.name, "visual": visual.name, "es_foto": video is None,
            "nombre": (d.get("nombre") or "").strip(), "cargo": (d.get("cargo") or "").strip(),
            "frases": d.get("frases") or [], "tramo": d.get("tramo") or {},
            "transcripcion": (d.get("transcripcion") or "")[:4000], "asr": d.get("asr", ""),
            "volanta": d.get("volanta", ""), "titulo": d.get("titulo", ""),
            "texto": d.get("texto", ""), "resumen": d.get("resumen", "")}


def _reel_declaracion(carpeta: Path, decl: dict, salida: Path, respaldo: str = "",
                      tema: str = "") -> Path:
    """El reel de una declaración (`declaracion.reel`) con el audio y la foto o el video de la carpeta."""
    import declaracion
    WORK_DIR.mkdir(exist_ok=True)
    audio = _audio_decl(carpeta, decl)
    if audio is None:
        raise FileNotFoundError(f"no encontré el audio de la declaración ({decl.get('audio')})")
    info = declaracion.reel(audio, carpeta / decl["visual"], salida,
                            nombre=decl.get("nombre", ""), cargo=decl.get("cargo", ""),
                            frases=decl.get("frases"), tramo=decl.get("tramo"),
                            es_foto=decl.get("es_foto", True), respaldo=respaldo,
                            work_dir=WORK_DIR / f"decl_{_slug(carpeta.name)}", tema=tema,
                            hablantes=decl.get("hablantes"))
    return Path(info["archivo"])


# 3/11/2026 (pedido del usuario): lo que llega SOLO con fotos y con texto suficiente para una nota
# periodística sale como las notas de la mañana: carrusel explicativo en Instagram (portada con la
# foto + láminas que cuentan la nota), la foto con el link en Facebook y la nota web. Con audio
# (declaración) o con video sigue siendo reel. Apagado: CORR_CARRUSEL=0.
# 4/11/2026 (pedido del usuario): también con UNA sola foto y aunque el vecino escriba poco: se mide la
# nota ya redactada, no lo que mandó. Por debajo del mínimo no hay con qué armar láminas sin inventar.
CORR_CARRUSEL_PALABRAS = 20


def _formato_corresponsal(texto: str, audio=None, video=None) -> str:
    """"carrusel" o "reel" según el material: fotos solas (una o varias) con una nota de al menos
    CORR_CARRUSEL_PALABRAS palabras → carrusel; todo lo demás → reel."""
    if (get("CORR_CARRUSEL") or "1").strip().lower() in ("0", "false", "no", "off"):
        return "reel"
    if audio or video:
        return "reel"
    try:
        minimo = int(get("CORR_CARRUSEL_PALABRAS") or CORR_CARRUSEL_PALABRAS)
    except ValueError:
        minimo = CORR_CARRUSEL_PALABRAS
    return "carrusel" if len((texto or "").split()) >= minimo else "reel"


def _tema_carrusel(rows: list, fila: dict | None = None) -> str:
    """El color del carrusel: el que sigue al último carrusel de corresponsal (blanco, grafito y
    naranja intercalados, como los de la mañana). El de la revisión se respeta al publicar."""
    from carrusel_notas import TEMAS_INTERCALADOS as temas
    if fila and fila.get("tema_carrusel") in temas:
        return fila["tema_carrusel"]
    ultimo = next((r.get("tema_carrusel") for r in reversed(rows or []) if r.get("tema_carrusel")), "")
    return temas[(temas.index(ultimo) + 1) % len(temas)] if ultimo in temas else temas[0]


# Una lámina que cuenta lo que la nota NO dice («Los datos no informados del evento», prueba del 10/11/2026) no
# explica nada: se saca. Si eran todas así, quedan las de los párrafos.
# Solo lo que habla de la NOTA o de los datos que faltan: «la policía no informó la identidad» es noticia y queda.
_LAMINA_FALTANTE = re.compile(
    r"\b(datos|detalles|informaci[oó]n)\s+(no|sin)\s+(informad|especificad|precisad|detallad|difundid|disponible)"
    r"|\b(la|esta|dicha)\s+(informaci[oó]n|nota|publicaci[oó]n|texto|fuente)\b[^.]{0,80}?\bno\s+"
    r"(especific|detall|precis|inclu|mencion|inform|aport)", re.I)


def _sin_faltantes(laminas: list | None) -> list:
    return [l for l in (laminas or []) if not _LAMINA_FALTANTE.search(f"{l.get('titulo', '')} {l.get('texto', '')}")]


def _placas_carrusel_corr(fotos: list, clave: str, volanta: str, titular: str, texto: str,
                          bajada: str, tema: str, laminas: list | None = None) -> list:
    """Las placas del carrusel (las mismas de las notas de la mañana): portada con la primera foto y
    las láminas que explican la nota; las demás fotos del envío van en las láminas y, con una sola
    foto, las láminas son de texto, como a la mañana. `laminas`: las que ya escribió la IA en la
    revisión (sin ellas se le piden de nuevo). Sin lámina no hay carrusel: ValueError."""
    from carrusel_notas import (_carrusel_explicativo, _laminas_de_oraciones, _laminas_de_parrafos,
                                portada_sin_placa)
    from utils import gemini
    cuerpo = [p.strip() for p in (texto or "").split("\n") if p.strip()]
    nota = {"image": str(fotos[0]), "key": f"corresponsal:{clave}"}

    def escribir(v, t, c):
        return (_sin_faltantes(laminas or gemini.laminas_explicativas(v, t, c, minimo=2))
                or _laminas_de_parrafos(cuerpo) or _laminas_de_oraciones(cuerpo))

    # Si la primera foto YA ES una placa armada (un flyer, una placa de noticia), la portada va con la
    # imagen sola, sin nuestro texto al lado (pedido del usuario 11/11/2026). CORR_PORTADA_PLACA=0 lo apaga.
    # 16/12/2026: solo si es vertical o cuadrada; un afiche apaisado lleva la placa con el titular.
    sola = ((get("CORR_PORTADA_PLACA") or "1").strip().lower() not in ("0", "no", "false", "off")
            and portada_sin_placa(fotos[0]))
    if sola:
        logger.info("La primera foto es un afiche vertical o cuadrado: la portada del carrusel va sin texto.")
    placas = _carrusel_explicativo(nota, volanta, titular, cuerpo, bajada or (cuerpo[0] if cuerpo else ""),
                                   _site(), escribir=escribir, tema=tema,
                                   fotos_extra=[str(f) for f in fotos[1:]], portada_sola=sola)
    if len(placas) < 2:
        raise ValueError("la nota no alcanza para una lámina además de la portada")
    return placas


def _portada_fb_corr(fotos: list, clave: str, volanta: str, titular: str, texto: str, bajada: str,
                     tema: str) -> Path | None:
    """La portada del carrusel para Facebook (16/12/2026): la misma de Instagram, sin «01» ni «Deslizá y seguí
    leyendo», porque ahí va sola (como las notas de la mañana). None si falla: sale la de Instagram."""
    try:
        from carrusel_notas import _carrusel_explicativo, portada_sin_placa
        cuerpo = [p.strip() for p in (texto or "").split("\n") if p.strip()]
        sola = ((get("CORR_PORTADA_PLACA") or "1").strip().lower() not in ("0", "no", "false", "off")
                and portada_sin_placa(fotos[0]))
        return Path(_carrusel_explicativo(
            {"image": str(fotos[0]), "key": f"corresponsal:{clave}:fb"}, volanta, titular, cuerpo,
            bajada or (cuerpo[0] if cuerpo else ""), _site(), tema=tema, numerar=False, portada_sola=sola,
            escribir=lambda v, t, c: [{"titulo": titular, "texto": bajada or titular}])[0])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[facebook] no pude armar la portada sin numerar ({e}); va la de Instagram.")
        return None


def _hoja_carrusel(placas: list, slug: str) -> str:
    """Las placas en fila, en una imagen subida a Wix, para verlas en el mail de revisión. "" si falla."""
    try:
        from PIL import Image
        w, h, m = 270, 338, 8
        hoja = Image.new("RGB", (m + len(placas) * (w + m), h + 2 * m), (235, 235, 235))
        for i, p in enumerate(placas):
            hoja.paste(Image.open(p).convert("RGB").resize((w, h)), (m + i * (w + m), m))
        WORK_DIR.mkdir(exist_ok=True)
        destino = WORK_DIR / f"prev_{slug}_carrusel.jpg"
        hoja.save(destino, quality=85)
        return wix._subir_imagen_directo(wix._headers(), destino, f"revision-{slug}-carrusel"[:80],
                                         "image/jpeg")[1]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude armar la vista del carrusel para revisar ({e}); el mail va sin ella.")
        return ""


def _corresponsal_foto_etapa1(carpeta: Path, ctx: dict, uploader: str, dry_run: bool,
                              video: Path | None = None) -> bool:
    """ETAPA 1 del CORRESPONSAL-FOTO: subcarpeta con contexto.txt (ORIGEN corresponsal) + foto,
    SIN video ni Word. Redacta la nota con IA desde la descripción del vecino, crea un BORRADOR en
    Wix (para poder previsualizar/corregir/borrar desde el mail) y avisa por mail para revisar. Al
    aprobar (etapa 2) se publica la nota web y se postea el reel a las redes.

    DECLARACIÓN (pedido 2026-10-10): si la carpeta trae un AUDIO (lo que dice alguien), la nota sale
    de la transcripción y el reel es el de `declaracion.py` (nombre, cargo, frases que cambian y el
    espectro), con la foto o con `video` de fondo. Devuelve False solo si venía con `video` y el
    audio no sirvió: el que llama sigue con el desgrabado del video de siempre."""
    fotos = [p for p in sorted(carpeta.iterdir())
             if p.is_file() and p.suffix.lower() in IMG_EXTS]
    audio = _audio_de(carpeta)
    if not fotos and not (audio and video):
        logger.error(f"Corresponsal-foto '{carpeta.name}': no hay foto para procesar.")
        return True
    rows = _leer_ledger()
    fila = _buscar_fila(rows, carpeta.name)
    if not dry_run and fila and fila.get("estado") in ("borrador_foto_corr", "publicado_foto_corr"):
        logger.info(f"El corresponsal-foto '{carpeta.name}' ya fue procesado (estado={fila['estado']}).")
        _avisar_nombre_repetido(carpeta.name, fila, kind="foto de corresponsal")
        return True

    # Lo que ESCRIBIÓ el vecino. Se lee UNA vez y ANTES del try, porque hace dos cosas: es el
    # respaldo si Gemini no contesta, y es la fuente contra la que se corrige la grafía más
    # abajo. Estaba definido solo adentro del `except`, y el 2026-09-21 volteó dos notas
    # reales con «UnboundLocalError: desc» — justo por el camino BUENO, el que no falla.
    desc = (ctx.get("descripcion") or "").strip()
    from utils import gemini
    # Varios audios con quién habla en cada uno (07/11/2026): la IA sabe de quién es cada tramo y el
    # reel cambia el nombre y el cargo cuando cambia la persona.
    hablantes = _hablantes(carpeta, ctx.get("habla", "")) if audio else []
    ctx_ia = dict(ctx, habla=_habla_para_ia(hablantes)) if hablantes else ctx
    decl = _declaracion_ia(audio, video, fotos, desc, ctx_ia) if audio else None
    if decl and hablantes:
        decl["hablantes"] = hablantes
        if len({(h["nombre"], h["cargo"]) for h in hablantes}) > 1:
            decl["nombre"], decl["cargo"] = _nombres_juntos(hablantes), ""
        logger.info("Declaración de varias personas: "
                    + " · ".join(f"{h['desde']:.0f}s {h['nombre']}" for h in hablantes))
    if video and not decl:
        return False
    if decl:
        nota = {k: decl[k] for k in ("volanta", "titulo", "texto", "resumen")}
        if not fotos:
            # Con video de fondo: un cuadro del video para la galería de la nota web.
            fotos = [frame_at(video, 1.0, WORK_DIR / f"decl_{_slug(carpeta.name)}_portada.jpg")]
    else:
        # IA: redactar la nota (volanta/título/texto/resumen) desde la descripción + la foto.
        try:
            nota = gemini.nota_desde_foto(desc, fotos[0], lugar=ctx.get("lugar", ""))
        except Exception as e:
            logger.error(f"Gemini falló al redactar el corresponsal-foto ({e}); uso la descripción cruda.")
            nota = {"volanta": "", "titulo": (desc.split("\n")[0][:80] or "Envío de corresponsal"),
                    "texto": desc, "resumen": desc[:280]}
    volanta = nota.get("volanta", ""); titular = nota.get("titulo", "")
    texto = nota.get("texto", ""); resumen = nota.get("resumen", "") or titular
    # Igual que en el desgrabador: la grafía de los nombres y las siglas la manda lo que el
    # vecino ESCRIBIÓ, no cómo lo reescribió la IA (pedido 2026-09-20).
    escrito = "\n".join(x for x in (desc, ctx.get("habla", "")) if x)
    if escrito:
        from utils import grafia
        _c = grafia.corregir_campos({"volanta": volanta, "titular": titular,
                                     "bajada": resumen, "texto": texto}, escrito)
        volanta, titular = _c["volanta"], _c["titular"]
        resumen, texto = _c["bajada"], _c["texto"]
    titular = _asegurar_titulo(titular, texto, resumen, volanta)
    formato = "reel" if decl else _formato_corresponsal(texto or desc, audio, video)
    if decl:
        # El reel de la declaración no lleva la portada de la especificación v1.0: lleva el nombre,
        # el cargo y las frases.
        bajada_reel, tarjetas = "", []
    else:
        # Especificación editorial v1.0 (pedido 2026-10-02): volanta «Localidad · Tema», titular de
        # 6 a 12 palabras y una bajada de 8 a 16 para la portada del reel.
        volanta, titular, bajada_reel = _titulacion_espec(texto, titular, volanta,
                                                          ctx.get("lugar", ""), desc, _fecha_larga())
        # Varias fotos: cada una después de la primera lleva su caja con un dato de la nota
        # (pedido 2026-10-04), y el texto cambia JUNTO con la foto (2026-10-17): una tarjeta por
        # foto, ni una más. Se calculan UNA vez y quedan en el ledger para el reel definitivo.
        # UNA sola foto (vertical u horizontal): las cajas NARRAN la noticia sobre la misma
        # imagen (pedido 2026-10-14; desde el 17/10 también la horizontal, que salía sin
        # cajas que cambian): título y después hasta 3 tarjetas.
        n = len(fotos) - 1 if len(fotos) > 1 else NARRAR_VERTICAL
        tarjetas = (gemini.tarjetas_fotos(texto or desc, n, volanta, titular)
                    if n > 0 and (texto or desc) and formato == "reel" else [])
    title = f"{volanta} — {titular}" if volanta else titular

    if dry_run:
        logger.info(f"[dry-run] corresponsal-foto «{title}» ({bajada_reel or 'sin bajada'}): "
                    f"nota web (borrador) + {formato} a redes. Tarjetas: {tarjetas}"
                    + (f" · DECLARACIÓN de {decl['nombre']} ({decl['cargo']}), frases {decl['frases']}, "
                       f"tramo {decl['tramo']}" if decl else ""))
        return True

    # Borrador en Wix (habilita «Corregir texto» / «Borrar» por botón + nota web al aprobar) y
    # reel de previsualización. Ambos best-effort: si Wix falla, sigue sin nota web/edición.
    draft_id = ""
    try:
        info = wix.crear_borrador_galeria(title, titular + ("\n\n" + texto if texto else ""),
                                          fotos, video_urls=[], page=0, description=resumen)
        draft_id = info["draft_id"]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[wix] no pude crear el borrador del corresponsal-foto ({e}); sigue sin nota web.")
    # Bloque blanco o grafito si el reel sale 4:5 (se alternan; ver `_tema_4x5`).
    from video import tema_usado
    tema = _tema_4x5(rows, fila)
    tema_usado(reset=True)
    if decl:
        reel_url = ""
        try:
            reel_url = upload_reel(_reel_declaracion(
                carpeta, decl, WORK_DIR / f"prev_{_slug(carpeta.name)}.mp4", respaldo=titular,
                tema=tema))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No pude armar el reel de la declaración para revisar ({e}); el mail va "
                           f"sin ese botón.")
    elif formato == "carrusel":
        # Fotos solas con texto de nota: el carrusel de las notas de la mañana (3/11/2026). Las
        # láminas se escriben una vez y quedan en el ledger para publicar lo mismo que se revisó.
        reel_url, laminas, hoja_url = "", [], ""
        tema_c = _tema_carrusel(rows, fila)
        try:
            laminas = gemini.laminas_explicativas(volanta, titular, texto, minimo=2) or []
            placas = _placas_carrusel_corr(fotos, carpeta.name, volanta, titular, texto,
                                           bajada_reel or resumen, tema_c, laminas)
            hoja_url = _hoja_carrusel(placas, _slug(carpeta.name))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No pude armar el carrusel para revisar ({e}); se arma al publicar.")
    else:
        # Lo que llega por WhatsApp va con la especificación visual v1.0 (pedido 2026-10-02).
        reel_url = _reel_preview(fotos, _slug(carpeta.name), titular=titular,
                                 resumen=bajada_reel or resumen, volanta=volanta, cuerpo=texto,
                                 estilo="corresponsal", tarjetas=tarjetas, tema=tema)
    tema = tema_usado()

    if fila is None:
        fila = {"file": carpeta.name}
        rows.append(fila)
    fila.update({
        "uploader": uploader or fila.get("uploader", ""),
        "fecha_recibido": datetime.now().isoformat(timespec="seconds"),
        "hay_noticia": True, "es_placa": True, "corr_foto": True,
        "volanta": volanta, "titulo": titular, "resumen": resumen, "texto": texto,
        "bajada_reel": bajada_reel, "escrito": desc, "tarjetas_fotos": tarjetas,
        "draft_id": draft_id, "reel_url": reel_url, "estado": "borrador_foto_corr",
        "origen": ctx.get("origen", ""), "corresponsal_nombre": ctx.get("nombre", ""),
        "corresponsal_celular": ctx.get("celular", ""), "corresponsal_lugar": ctx.get("lugar", ""),
        "autorizacion": ctx.get("autorizacion", ""),
        "decl": {k: v for k, v in (decl or {}).items()
                 if k not in ("volanta", "titulo", "texto", "resumen")} or None,
    })
    if tema:
        fila["tema_4x5"] = tema
    fila["formato"] = formato
    if formato == "carrusel":
        fila.update({"tema_carrusel": tema_c, "laminas": laminas, "carrusel_prev": hoja_url})
    _guardar_ledger(rows)
    logger.info(f"Corresponsal-foto registrado como BORRADOR (draft_id={draft_id or '—'}, {formato}).")

    # Números habilitados (`CORRESPONSALES_DIRECTO`): se publica ya mismo, sin mail de revisión.
    # Pero NUNCA sin texto: sin lo que escribió el corresponsal la nota sale vacía («Envío de
    # un corresponsal», 2026-10-04). Eso va a revisión como cualquier otro envío.
    if not desc and _publica_directo(ctx.get("celular", "")):
        logger.warning("Llegó sin texto: aunque el número publica directo, va a revisión.")
    elif _publica_directo(ctx.get("celular", "")):
        logger.info(f"Publicación DIRECTA, sin revisión: el número {ctx.get('celular')} está "
                    f"habilitado.")
        # Con freno (07/11/2026): «se publica en 10 minutos» por WhatsApp y lo publica el reloj de
        # Supabase (o el editor, con «Publicar ya»); si lo frena, le llegan los botones de revisión.
        from utils import editor_wa
        if not dry_run and editor_wa.freno(nombre=carpeta.name, tipo="carpeta", titulo=titular,
                                           quien=ctx.get("nombre", ""), reel_url=reel_url, draft_id=draft_id,
                                           celular=ctx.get("celular", ""), vista_url=hoja_url):
            fila["publicacion_directa"] = True
            _guardar_ledger(rows)
            logger.info("=== Corresponsal-foto (etapa 1): avisado al editor, se publica en 10 minutos ===")
            return True
        try:
            fila["publicacion_directa"] = True
            _guardar_ledger(rows)
            _corresponsal_foto_publish(fila, dry_run=False)
            logger.info("=== Corresponsal-foto (etapa 1): publicado directo ===")
            return True
        except Exception as e:  # noqa: BLE001
            logger.error(f"La publicación directa falló ({e}); va el mail de revisión.")

    botones = _botones_foto(carpeta.name, draft_id, reel_url)
    que = "Declaración de corresponsal" if decl else "Foto de corresponsal"
    material = ("audio + " + ("video" if video else "foto")) if decl else "foto"
    extra_decl = (f"<p style='color:#555'>🎙️ Habla: <b>{_hesc(decl['nombre'] or '¿?')}</b>"
                  f"{' — ' + _hesc(decl['cargo']) if decl['cargo'] else ''}<br>"
                  f"<span style='font-size:13px;color:#888'>Transcripción: "
                  f"{_hesc(decl['transcripcion'][:600])}</span></p>") if decl else ""
    html = (f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
            f"<h2 style='color:#e2620c'>{que} por revisar</h2>"
            f"<p style='color:#888;font-size:13px'>{_hesc(ctx.get('nombre',''))} · "
            f"{_hesc(ctx.get('lugar',''))} · {material}</p>"
            f"<p style='font-size:19px'><b>{_hesc(titular)}</b></p>" + extra_decl +
            f"<p style='white-space:pre-wrap'>{_hesc(texto or resumen)}</p>"
            + (f"<p>Al aprobar se publica la <b>nota web</b>, el <b>carrusel</b> en Instagram (como "
               f"las notas de la mañana) y la foto con el link de la nota en <b>Facebook</b> (nota "
               f"redactada por IA). Con los botones podés corregir el texto o borrar el borrador:</p>"
               + (f"<p><img src='{_hesc(hoja_url)}' alt='Carrusel' style='width:100%;"
                  f"border-radius:6px'></p>" if hoja_url else "")
               if formato == "carrusel" else
               f"<p>Al aprobar se publica la <b>nota web</b> y se postea el <b>reel</b> de la foto a "
               f"<b>Facebook/Instagram + YouTube Short + TikTok</b> (nota redactada por IA). Con los "
               f"botones "
               f"podés previsualizar el reel, corregir el texto o borrar el borrador:</p>") +
            f"<div style='margin:18px 0'>{botones}</div>"
            f"<p style='color:#777;font-size:13px'>Si no ves los botones, aprobá moviendo la carpeta "
            f"«{_hesc(carpeta.name)}» a APROBADAS en Drive.</p></div>")
    _enviar_aviso(f"{que} por revisar: {titular}",
                  f"{que} para revisar: «{title}».\nPara publicarla, mové la carpeta "
                  f"«{carpeta.name}» a APROBADAS.", html=html)
    if not dry_run:
        from utils import editor_wa
        editor_wa.avisar_revision(nombre=carpeta.name, tipo="carpeta", titulo=titular, resumen=resumen or texto,
                                  quien=ctx.get("nombre", ""), reel_url=reel_url, draft_id=draft_id,
                                  vista_url=hoja_url)
    logger.info("=== Corresponsal-foto (etapa 1): fin ===")
    return True


def _corresponsal_foto_publish(fila: dict, dry_run: bool) -> None:
    """ETAPA 2 del CORRESPONSAL-FOTO (al aprobar): publica la NOTA WEB (borrador de Wix con el reel
    embebido) y postea el reel a Facebook/Instagram + YouTube Short + TikTok. SIN firma. La descripción sale
    SEO con IA: completa en YouTube y recortada a 5 hashtags en IG/FB. Sincroniza la corrección de
    texto si se editó el borrador."""
    if fila.get("estado") == "publicado_foto_corr":
        logger.info(f"El corresponsal-foto '{fila['file']}' ya estaba publicado.")
        return
    carpeta = _find_folder(fila["file"])
    fotos = [p for p in sorted(carpeta.iterdir())
             if p.is_file() and p.suffix.lower() in IMG_EXTS] if carpeta else []
    decl = fila.get("decl") or None
    if decl and carpeta and _audio_decl(carpeta, decl) is None:
        logger.error(f"No encontré el audio de la declaración '{fila['file']}': va como foto.")
        decl = None
    if decl and not fotos and carpeta and (carpeta / decl.get("visual", "")).is_file():
        # Declaración con video de fondo: un cuadro del video para la nota web.
        fotos = [frame_at(carpeta / decl["visual"], 1.0,
                          WORK_DIR / f"decl_{_slug(fila['file'])}_portada.jpg")]
    if not fotos:
        logger.error(f"No encontré la foto de '{fila['file']}' para postear.")
        return
    titular = fila.get("titulo", ""); volanta = fila.get("volanta", "")
    texto = fila.get("texto", ""); resumen = fila.get("resumen", "")
    draft_id = fila.get("draft_id", "")
    # Corrección de texto: si el borrador se corrigió en Wix (botón «Corregir texto») después de la
    # etapa 1, sincronizamos para que el reel/redes Y la nota web salgan con esa versión.
    if draft_id:
        volanta, titular, texto, resumen = _sincronizar_correccion(
            draft_id, volanta, titular, texto, resumen)
    # La bajada de la portada (especificación v1.0) vale mientras no se haya corregido el cuerpo:
    # si cambió, va el resumen nuevo.
    bajada_reel = fila.get("bajada_reel", "") if resumen == fila.get("resumen", "") else ""
    # SIN firma. Caption: la descripción de la especificación (150 a 220 palabras, 5 hashtags);
    # si no sale, el TEXTO del vecino (corregido) + hashtags, como antes. Completa en YouTube y
    # recortada a los primeros 5 hashtags en IG/FB.
    espec = _descripcion_espec(fila, titular, texto)
    cuerpo = espec.get("texto", "")
    if decl and decl.get("nombre"):
        # Como el reel de referencia (9/10): el posteo invita a escuchar a quien habla.
        cuerpo = (cuerpo + "\n\n" if cuerpo else "") + f"🎧 Escuchá las declaraciones de {decl['nombre']}."
    meta = _meta_corresponsal(volanta, titular, resumen, texto, cuerpo=cuerpo,
                              topicos=espec.get("hashtags"),
                              sobrio=espec.get("tema") == "fallecimiento")
    yt_desc = meta["descripcion"]
    # 28/11/2026: la pregunta para comentar (antes de los hashtags); nunca en un fallecimiento.
    con_pregunta = yt_desc
    if espec.get("tema") != "fallecimiento":
        from utils import pregunta_final as PF
        con_pregunta = PF.agregar(yt_desc, titular, texto)
    caption = _caption_ig(_solo_5_hashtags(con_pregunta), titular)

    # Fotos solas con texto de nota (3/11/2026): carrusel como las notas de la mañana, sin reel.
    carrusel = fila.get("formato") == "carrusel" and not decl

    if dry_run:
        logger.info(f"[dry-run] corresponsal-foto: nota web + {'carrusel' if carrusel else 'reel'} a "
                    f"redes (IG/FB recortado a 5 hashtags), «{titular}».")
        return

    plats = _platforms()
    estado = {"instagram": "omitido", "facebook": "omitido", "youtube": "omitido", "wix": "omitido"}
    reel_url, reel_local, placas = "", None, []
    if carrusel:
        # Las láminas de la revisión, salvo que se haya corregido el texto.
        sin_cambios = texto == fila.get("texto", "") and titular == fila.get("titulo", "")
        try:
            tema_c = _tema_carrusel(_leer_ledger(), fila)
            placas = _placas_carrusel_corr(fotos, fila["file"], volanta, titular, texto,
                                           bajada_reel or resumen, tema_c,
                                           fila.get("laminas") if sin_cambios else None)
            fila["tema_carrusel"] = tema_c
        except Exception as e:  # noqa: BLE001
            logger.error(f"No se pudo armar el carrusel del corresponsal ({e}); sale como reel.")
            carrusel = False
    # 1) Reel branded (30s) SIN firma quemada ni overlay del diario (la firma va en el caption).
    if not carrusel:
        try:
            from video import foto_a_reel, tema_usado
            WORK_DIR.mkdir(exist_ok=True)
            # El mismo bloque (blanco o grafito) que se vio en la revisión.
            tema = _tema_4x5(_leer_ledger(), fila)
            tema_usado(reset=True)
            if decl:
                # DECLARACIÓN (2026-10-10): audio + foto o video, con nombre, cargo y frases.
                reel_local = _reel_declaracion(carpeta, decl,
                                               WORK_DIR / f"corr_{_slug(fila['file'])}.mp4",
                                               respaldo=titular, tema=tema)
            else:
                # Especificación visual v1.0 para lo que llega por WhatsApp (pedido 2026-10-02).
                reel_local = foto_a_reel(fotos, WORK_DIR / f"corr_{_slug(fila['file'])}.mp4",
                                         overlay=False, titular=titular,
                                         resumen=bajada_reel or resumen,
                                         volanta=volanta, cuerpo=texto, estilo="corresponsal",
                                         tarjetas=fila.get("tarjetas_fotos") or [], tema=tema)
            if tema_usado():
                fila["tema_4x5"] = tema_usado()
            reel_url = upload_reel(reel_local)
        except Exception as e:
            logger.error(f"No se pudo armar el reel del corresponsal-foto: {e}")
            return
    # 2) YouTube Short (opcional, gateado por YT_SHORTS_ENABLED). Misma descripción (firma + SEO).
    yt_info = {}
    if _yt_enabled() and reel_local:
        try:
            from platforms import youtube_api
            privacy = (get("YT_SHORTS_PRIVACY") or "public").strip()
            yt_info = _retry(lambda: youtube_api.upload_short(
                reel_local, meta["titulo"], yt_desc,
                tags=meta["tags"], category_id=meta["category_id"], privacy=privacy,
                creds=_yt_creds()),
                etiqueta="[youtube] subir Short")
            estado["youtube"] = "ok"
            logger.info(f"[youtube] Short OK: {yt_info.get('short_url')}")
        except Exception as e:
            estado["youtube"] = f"falló: {e}"; logger.error(f"[youtube] Short FALLÓ: {e}")
    # 2.5) Nota web: embeber el reel (YouTube si salió) en el borrador y publicarlo.
    post_url = ""
    if not draft_id:
        # La etapa 1 no pudo crear el borrador. Pasó el 2026-09-21: el importador de
        # imágenes de Wix estuvo caído unos minutos y devolvió 500 en los cuatro intentos,
        # y con eso la nota salía a TODAS las redes y NUNCA llegaba a la web — en silencio,
        # porque el mail resumen decía «web=omitido», que se lee como una decisión y no
        # como una falla. Se reintenta acá: entre la etapa 1 y la aprobación pasan minutos
        # u horas, y para entonces Wix casi siempre volvió.
        titulo_web = f"{volanta} — {titular}" if volanta else titular
        try:
            info = _retry(lambda: wix.crear_borrador_galeria(
                titulo_web, titular + ("\n\n" + texto if texto else ""), fotos,
                video_urls=[], page=0, description=resumen),
                etiqueta="[wix] crear el borrador que faltó en la etapa 1")
            draft_id = info["draft_id"]
            fila["draft_id"] = draft_id
            logger.info(f"[wix] el borrador no existía (Wix falló en la etapa 1): lo creé "
                        f"ahora → {draft_id}")
        except Exception as e:                                   # noqa: BLE001
            estado["wix"] = f"falló: no había borrador y tampoco pude crearlo ({e})"
            logger.error(f"[wix] no había borrador y tampoco pude crearlo ahora: {e}")
    if draft_id:
        if yt_info.get("url"):
            try:
                _retry(lambda: wix.insertar_video_youtube(draft_id, yt_info["url"]),
                       etiqueta="[wix] embeber YouTube")
            except Exception as e:
                logger.error(f"[wix] no se pudo embeber el YouTube (la nota igual sale): {e}")
        try:
            res = _retry(lambda: wix.publicar_borrador(draft_id), etiqueta="[wix] publicar")
            post_url = (res or {}).get("url", ""); estado["wix"] = "ok"
            logger.info(f"[wix] nota publicada: {post_url}")
        except Exception as e:
            estado["wix"] = f"falló: {e}"; logger.error(f"[wix] FALLÓ: {e}")
    if carrusel:
        portada_fb = (_portada_fb_corr(fotos, fila["file"], volanta, titular, texto, bajada_reel or resumen,
                                       fila.get("tema_carrusel") or "claro") if "facebook" in plats else None)
        _publicar_carrusel_corr(placas, fotos[0], caption, post_url, plats, estado, fila, portada_fb)
    # 3) Reel a Instagram y Facebook con el caption.
    if "instagram" in plats and reel_url:
        try:
            res_ig = instagram.publish_reel(reel_url, caption); estado["instagram"] = "ok"
            fila["ig_media_id"] = (res_ig or {}).get("id", "") if isinstance(res_ig, dict) else ""
            logger.info("[instagram] reel OK")
        except Exception as e:
            estado["instagram"] = f"falló: {e}"; logger.error(f"[instagram] reel FALLÓ: {e}")
    if "facebook" in plats and reel_local:
        try:
            res_fb = facebook.publish_video(_caption_fb(caption, post_url), reel_local)
            estado["facebook"] = "ok"
            fila["fb_video_id"] = (res_fb or {}).get("id", "") if isinstance(res_fb, dict) else ""
            logger.info("[facebook] reel OK")
        except Exception as e:
            estado["facebook"] = f"falló: {e}"; logger.error(f"[facebook] reel FALLÓ: {e}")
    # 4) TikTok (publicación directa en el perfil).
    res_tt = _publicar_tiktok(reel_local, caption, estado)
    if (res_tt or {}).get('publish_id'):
        # El id se guarda TAMBIEN en modo borrador: sin el, estas notas nunca suman
        # metricas de TikTok en el ranking de corresponsales.
        fila['tiktok_publish_id'] = res_tt['publish_id']
        fila['tiktok_modo'] = res_tt.get('modo', '')
    # 5) Historias de IG y FB con el mismo reel.
    _publicar_historias(reel_url, reel_local, plats, estado, fila)

    rows = _leer_ledger()
    f2 = _buscar_fila(rows, fila["file"])
    if f2 is None:
        f2 = fila; rows.append(f2)
    f2.update({"estado": "publicado_foto_corr",
               "fecha_publicado": datetime.now().isoformat(timespec="seconds"),
               "estado_canales": estado, "post_url": post_url,
               "volanta": volanta, "titulo": titular, "resumen": resumen, "texto": texto,
               "ig_media_id": fila.get("ig_media_id", ""), "fb_video_id": fila.get("fb_video_id", ""),
               "ig_historia_id": fila.get("ig_historia_id", ""),
               "fb_historia_id": fila.get("fb_historia_id", "")})
    for k in ("tema_4x5", "tema_carrusel", "fb_post_id"):
        if fila.get(k):
            f2[k] = fila[k]
    f2["formato"] = "carrusel" if carrusel else "reel"
    if yt_info:
        f2.update({"yt_video_id": yt_info.get("id", ""),
                   "yt_url": yt_info.get("short_url") or yt_info.get("url", "")})
    _guardar_ledger(rows)
    _a_distribuidor(f2, reel_url, titular, resumen or texto, post_url, yt_info, reel_local)
    logger.info(f"Corresponsal-foto publicado: {estado}")
    _enviar_aviso(("Publicado directo (sin revisión): " if fila.get("publicacion_directa")
                   else "Corresponsal-foto publicado: ") + titular,
                  f"Se publicó la foto de corresponsal «{titular}»: web={estado['wix']}, "
                  f"IG={estado['instagram']}, FB={estado['facebook']}, YT={estado['youtube']}, "
                  f"TikTok={estado.get('tiktok', 'omitido')}{_historias_txt(estado)}.")
    links = _links_publicados(estado, post_url, fila.get("ig_media_id", ""),
                              fila.get("fb_video_id") or fila.get("fb_post_id", ""), yt_info)
    from utils import editor_wa
    editor_wa.confirmar_publicado(fila.get("file", ""), links)
    # Aviso al corresponsal por WhatsApp con los LINKS de cada red donde salió ok (SOLO-GRATIS).
    canales = [_WA_CANALES[k] for k in _WA_ORDEN if estado.get(k) == "ok"]
    _avisar_corresponsal_publicado(fila.get("corresponsal_celular", ""), canales, links)


def _publicar_carrusel_corr(placas: list, foto: Path, caption: str, post_url: str, plats,
                            estado: dict, fila: dict, portada_fb=None) -> None:
    """El corresponsal en formato carrusel (3/11/2026), como las notas de la mañana: el carrusel
    explicativo en Instagram, una FOTO con el link de la nota en Facebook (Facebook no lee la foto
    de una nota recién publicada; ver fb-preview) y la portada como historia en las dos.
    16/12/2026, pedido del usuario: en Facebook la foto es la PORTADA del carrusel de Instagram (con la
    placa y el titular; un afiche vertical o cuadrado va solo, como allá). CORR_FB_PLACA=0 vuelve a la
    foto del vecino sin placa."""
    if "instagram" in plats:
        try:
            res = instagram.publish_carousel(caption, placas)
            fila["ig_media_id"] = (res or {}).get("id", "") if isinstance(res, dict) else ""
            estado["instagram"] = "ok"
            logger.info(f"[instagram] carrusel OK ({len(placas)} placas)")
        except Exception as e:  # noqa: BLE001
            estado["instagram"] = f"falló: {e}"; logger.error(f"[instagram] carrusel FALLÓ: {e}")
    if "facebook" in plats:
        try:
            from PIL import Image, ImageOps
            # 22/11/2026: en la nube la carpeta de trabajo no existe si el corresponsal mandó SOLO fotos y la
            # corrida no armó ningún video antes → «No such file or directory» y Facebook quedaba sin publicar.
            WORK_DIR.mkdir(parents=True, exist_ok=True)
            jpg = WORK_DIR / f"fb_{_slug(fila['file'])}.jpg"
            placa = portada_fb or (placas[0] if placas else None)
            con_placa = bool(placa) and (get("CORR_FB_PLACA") or "1").strip() != "0" and Path(placa).is_file()
            img = ImageOps.exif_transpose(Image.open(placa if con_placa else foto)).convert("RGB")
            img.thumbnail((2048, 2048))
            img.save(jpg, quality=90)
            res = facebook.publish(_caption_fb(caption, post_url), jpg)
            fila["fb_post_id"] = (res or {}).get("id", "") if isinstance(res, dict) else ""
            estado["facebook"] = "ok"
            logger.info(f"[facebook] {'portada del carrusel' if con_placa else 'foto'} + link OK")
        except Exception as e:  # noqa: BLE001
            estado["facebook"] = f"falló: {e}"; logger.error(f"[facebook] foto FALLÓ: {e}")
    # 13/11/2026, pedido del usuario: «sacar las historias sobre carruseles, dejar solo reels».
    # CORR_CARRUSEL_HISTORIA=1 vuelve a subir la portada del carrusel como historia.
    if (get("CORR_CARRUSEL_HISTORIA") or "0").strip() != "1":
        logger.info("[historias] carrusel: sin historia (solo los reels van a historias)")
        return
    if not _historias_on() or not placas:
        return
    try:
        from story_image import compose_carrusel_story
        historia = compose_carrusel_story(placas[0], "", 1, _site())
    except Exception as e:  # noqa: BLE001
        logger.error(f"[historias] no pude armar la historia del carrusel: {e}")
        return
    for red, clave, publicar in (("instagram", "ig_historia", instagram.publish_story),
                                 ("facebook", "fb_historia", facebook.publish_story)):
        if red not in plats:
            continue
        if fila.get(f"{clave}_id"):
            estado[clave] = "ok"
            continue
        try:
            res = publicar(historia)
            fila[f"{clave}_id"] = (res or {}).get("id", "") if isinstance(res, dict) else ""
            estado[clave] = "ok"
            logger.info(f"[{red}] historia de la portada OK")
        except Exception as e:  # noqa: BLE001
            estado[clave] = f"falló: {e}"; logger.error(f"[{red}] historia FALLÓ: {e}")


def run_placa(folder: str = "", uploader: str = "", dry_run: bool = False) -> None:
    """ETAPA 1 de la FOTO-NOTA: subcarpeta de «videos notas actualidad» con Word + foto(s)
    SIN video. Crea la nota como BORRADOR en Wix (la/s foto/s TAL CUAL + el texto) y avisa
    por mail para revisar. NO publica nada. Al aprobar (mover la carpeta a APROBADAS, o el
    botón) se publica la nota web y se postea la FOTO a FB/IG con TODO el texto en el caption."""
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PROCESO REAL"
    logger.info(f"=== Foto-nota (etapa 1) [{modo}] — folder='{folder}' ===")
    carpeta = _find_folder(folder)
    if not carpeta:
        logger.error(f"No encontré la carpeta '{folder}' en {_videos_folder()}.")
        return
    # Corresponsal-FOTO (contexto.txt ORIGEN corresponsal + foto, SIN Word): camino aparte
    # (reel branded con firma, SOLO redes, sin nota web). Va ANTES de _placa_datos (que pide Word).
    ctx = _leer_contexto(carpeta)
    if ctx and "corresponsal" in (ctx.get("origen", "").lower()):
        _corresponsal_foto_etapa1(carpeta, ctx, uploader, dry_run)
        return
    datos = _placa_datos(carpeta)
    if not datos:
        logger.error(f"'{folder}' necesita un Word/txt con título + al menos una foto.")
        return
    _docx, fotos, volanta, titular, resumen, texto, title, body = datos

    rows = _leer_ledger()
    fila = _buscar_fila(rows, carpeta.name)
    if not dry_run and fila and fila.get("estado") in ("borrador_placa", "publicado_placa"):
        logger.info(f"La foto-nota '{carpeta.name}' ya fue procesada (estado={fila['estado']}).")
        _avisar_nombre_repetido(carpeta.name, fila, kind="foto-nota")
        return

    if dry_run:
        logger.info(f"[dry-run] foto-nota «{title}»: {len(fotos)} foto(s) tal cual + texto.\n"
                    f"  VOLANTA: {volanta}\n  TÍTULO: {titular}")
        return

    draft_id = ""
    try:
        info = wix.crear_borrador_galeria(title, body, fotos, video_urls=[], page=0, description=resumen)
        draft_id = info["draft_id"]
    except Exception as e:
        logger.error(f"[wix] no se pudo crear el borrador: {e}")
        return

    # Reel de previsualización (para el botón «Previsualizar reel» del mail). Best-effort.
    # Con el bloque abajo, como todo (2026-10-18); el tema queda anotado para el definitivo.
    from video import tema_usado
    tema = _tema_4x5(rows, fila)
    tema_usado(reset=True)
    reel_url = _reel_preview(fotos, _slug(carpeta.name), titular=titular, resumen=resumen,
                             volanta=volanta, cuerpo=texto, estilo="corresponsal", tema=tema)
    tema = tema_usado() or tema

    if fila is None:
        fila = {"file": carpeta.name}
        rows.append(fila)
    fila.update({
        "uploader": uploader or fila.get("uploader", ""),
        "fecha_recibido": datetime.now().isoformat(timespec="seconds"),
        "hay_noticia": True, "es_placa": True, "volanta": volanta, "titulo": titular,
        "resumen": resumen, "texto": texto, "draft_id": draft_id, "reel_url": reel_url,
        "estado": "borrador_placa", "tema_4x5": tema,
    })
    _guardar_ledger(rows)
    logger.info(f"Foto-nota registrada como BORRADOR (draft_id={draft_id}).")

    botones = _botones_foto(carpeta.name, draft_id, reel_url)
    html = (f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
            f"<h2 style='color:#e2620c'>Foto-nota por revisar</h2>"
            f"<p style='color:#888;font-size:13px'>{_hesc(volanta)} · {len(fotos)} foto(s)</p>"
            f"<p style='font-size:19px'><b>{_hesc(titular)}</b></p>"
            f"<p style='white-space:pre-wrap'>{_hesc(texto or resumen)}</p>"
            f"<p>Está como <b>borrador en Wix</b> con la foto y el texto. Para PUBLICAR "
            f"(nota web con el reel + reel de la foto a Facebook/Instagram, YouTube y TikTok con el texto):</p>"
            f"<div style='margin:18px 0'>{botones}</div>"
            f"<p style='color:#777;font-size:13px'>Si no ves los botones, aprobá moviendo la "
            f"carpeta «{_hesc(carpeta.name)}» a APROBADAS en Drive.</p></div>")
    _enviar_aviso(f"Foto-nota por revisar: {titular}",
                  f"Foto-nota para revisar: «{title}».\nPara publicarla, mové la carpeta "
                  f"«{carpeta.name}» a APROBADAS.", html=html)
    logger.info("=== Foto-nota (etapa 1): fin ===")


def run_placa_publish(folder: str = "", dry_run: bool = False) -> None:
    """ETAPA 2 de la FOTO-NOTA (al aprobar): arma el reel branded de la/s foto/s, lo sube al
    canal de YouTube (Diario La Campaña) con su descripción, lo embebe en la nota web y la
    publica, y postea el reel a FB/IG con TODO el texto en el caption. Mismo alcance que las
    notas de video (reel → YouTube + web con el reel + redes)."""
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PUBLICACIÓN REAL"
    logger.info(f"=== Foto-nota (etapa 2: publicar) [{modo}] — folder='{folder}' ===")
    rows = _leer_ledger()
    fila = _buscar_fila(rows, folder) if folder else None
    if fila is None:
        pend = [r for r in rows if r.get("es_placa") and r.get("estado") == "borrador_placa"]
        fila = pend[-1] if pend else None
    if fila is None:
        logger.error(f"No hay foto-nota pendiente para '{folder}'.")
        return
    if fila.get("estado") == "publicado_placa":
        logger.info(f"La foto-nota '{fila['file']}' ya estaba publicada.")
        return

    # Corresponsal-FOTO: camino propio (nota web + reel a redes + aviso al vecino por WhatsApp).
    if fila.get("corr_foto"):
        _corresponsal_foto_publish(fila, dry_run)
        return

    carpeta = _find_folder(fila["file"])
    fotos = [p for p in sorted(carpeta.iterdir())
             if p.is_file() and p.suffix.lower() in IMG_EXTS] if carpeta else []
    if not fotos:
        logger.error(f"No encontré las fotos de '{fila['file']}' para postear.")
        return

    titular = fila.get("titulo", ""); volanta = fila.get("volanta", "")
    texto = fila.get("texto", ""); resumen = fila.get("resumen", "")
    draft_id = fila.get("draft_id", "")
    # Corrección de texto: si el borrador se corrigió en Wix después de la etapa 1, sincronizamos
    # para que el reel a FB/IG/YouTube salga con esa versión (la web ya sale corregida al publicar).
    if draft_id:
        volanta, titular, texto, resumen = _sincronizar_correccion(
            draft_id, volanta, titular, texto, resumen)
    title = f"{volanta} — {titular}" if volanta else titular
    site = _site()
    # TODO el texto en el caption (pedido del usuario): título + cuerpo completo + CTA.
    # Si el vecino escribió largo y no entra en Instagram, `_caption_ig` lo resume en vez de
    # dejar que la API lo corte a mitad de palabra y se lleve puesto el link.
    caption = _caption_ig(f"{titular}\n\n{texto}\n\n📲 Seguí leyendo en {site}".strip(), titular)

    if dry_run:
        meta = _youtube_meta(volanta, titular, resumen, texto) if _yt_enabled() else {}
        logger.info(f"[dry-run] publicaría foto-nota «{title}» con {len(fotos)} foto(s): reel branded "
                    f"a FB/IG (caption completo) + YouTube Short embebido en la nota web.\n"
                    f"YouTube: {'(desactivado)' if not meta else meta.get('titulo')}\n"
                    f"Descripción YT:\n{meta.get('descripcion', '(omitida)')}")
        return

    plats = _platforms()
    # Estado por canal (mismo «panel» que las notas de video): IG/FB/YouTube/Wix.
    estado = {"instagram": "omitido", "facebook": "omitido",
              "youtube": "omitido", "wix": "omitido"}

    # 1) REEL: la/s foto/s convertida/s a un reel vertical branded (fondo naranja + logo +
    # placa de cierre), ~30 s, SIN el overlay del diario ni el texto del zócalo (pedido del
    # usuario 2026-07-27). La radio (transcriber_radio.run_placa_radio) sí lleva overlay+zócalo.
    # Se arma ANTES de publicar la web para poder subirlo a YouTube y embeberlo en la nota.
    reel_url, reel_local = "", None
    try:
        from video import foto_a_reel
        WORK_DIR.mkdir(exist_ok=True)
        reel_local = foto_a_reel(fotos, WORK_DIR / f"placa_{_slug(fila['file'])}.mp4",
                                 overlay=False, titular=titular, resumen=resumen,
                                 volanta=volanta, cuerpo=texto, estilo="corresponsal",
                                 tema=_tema_4x5(rows, fila))
        reel_url = upload_reel(reel_local)
    except Exception as e:
        logger.error(f"No se pudo armar el reel de la foto-nota: {e}")

    # 2) YouTube Short: el MISMO reel branded sube al canal DIARIO LA CAMPAÑA con título +
    # descripción SEO (igual que las notas de video). Reusa `_youtube_meta` (Gemini + fallback).
    yt_info = {}
    if _yt_enabled() and reel_local:
        try:
            from platforms import youtube_api
            meta = _youtube_meta(volanta, titular, resumen, texto)
            privacy = (get("YT_SHORTS_PRIVACY") or "public").strip()
            yt_info = _retry(
                lambda: youtube_api.upload_short(
                    reel_local, meta["titulo"], meta["descripcion"],
                    tags=meta["tags"], category_id=meta["category_id"], privacy=privacy,
                creds=_yt_creds()),
                etiqueta="[youtube] subir Short")
            estado["youtube"] = "ok"
            logger.info(f"[youtube] Short OK: {yt_info.get('short_url')}")
        except Exception as e:
            estado["youtube"] = f"falló: {e}"
            logger.error(f"[youtube] Short FALLÓ tras reintentos: {e}")
    elif not _yt_enabled():
        logger.info("[youtube] desactivado (YT_SHORTS_ENABLED=0).")

    # 3) Nota web: embeber el reel (YouTube, si salió) DENTRO del borrador y recién PUBLICAR,
    # así la web queda «como nota con el reel» y no solo la galería de fotos.
    post_url = ""
    if not draft_id:
        # Mismo caso que en el corresponsal-foto: si Wix estaba caído en la etapa 1, no hay
        # borrador y sin esto la nota salía a todas las redes menos a la web, en silencio.
        try:
            info = _retry(lambda: wix.crear_borrador_galeria(
                title, titular + ("\n\n" + texto if texto else ""), fotos,
                video_urls=[], page=0, description=resumen),
                etiqueta="[wix] crear el borrador que faltó en la etapa 1")
            draft_id = info["draft_id"]
            fila["draft_id"] = draft_id
            logger.info(f"[wix] el borrador no existía (Wix falló en la etapa 1): lo creé "
                        f"ahora → {draft_id}")
        except Exception as e:                                   # noqa: BLE001
            estado["wix"] = f"falló: no había borrador y tampoco pude crearlo ({e})"
            logger.error(f"[wix] no había borrador y tampoco pude crearlo ahora: {e}")
    if draft_id:
        if yt_info.get("url"):
            try:
                _retry(lambda: wix.insertar_video_youtube(draft_id, yt_info["url"]),
                       etiqueta="[wix] embeber YouTube")
            except Exception as e:
                logger.error(f"[wix] no se pudo embeber el YouTube (la nota igual sale con las "
                             f"fotos): {e}")
        try:
            res = _retry(lambda: wix.publicar_borrador(draft_id), etiqueta="[wix] publicar")
            post_url = (res or {}).get("url", "")
            estado["wix"] = "ok"
            logger.info(f"[wix] nota publicada: {post_url}")
        except Exception as e:
            estado["wix"] = f"falló: {e}"; logger.error(f"[wix] FALLÓ: {e}")

    # 4) Reel a Instagram y Facebook con TODO el texto en el pie.
    if "instagram" in plats and reel_url:
        try:
            instagram.publish_reel(reel_url, caption); estado["instagram"] = "ok"
            logger.info("[instagram] reel OK")
        except Exception as e:
            estado["instagram"] = f"falló: {e}"; logger.error(f"[instagram] reel FALLÓ: {e}")
    if "facebook" in plats and reel_local:
        try:
            facebook.publish_video(_caption_fb(caption, post_url), reel_local)
            estado["facebook"] = "ok"
            logger.info("[facebook] reel OK")
        except Exception as e:
            estado["facebook"] = f"falló: {e}"; logger.error(f"[facebook] reel FALLÓ: {e}")
    # 5) TikTok (publicación directa en el perfil).
    res_tt = _publicar_tiktok(reel_local, caption, estado)
    if (res_tt or {}).get('publish_id'):
        # El id se guarda TAMBIEN en modo borrador: sin el, estas notas nunca suman
        # metricas de TikTok en el ranking de corresponsales.
        fila['tiktok_publish_id'] = res_tt['publish_id']
        fila['tiktok_modo'] = res_tt.get('modo', '')
    # 6) Historias de IG y FB con el mismo reel.
    _publicar_historias(reel_url, reel_local, plats, estado, fila)

    fila.update({"estado": "publicado_placa", "post_url": post_url,
                 "fecha_publicado": datetime.now().isoformat(timespec="seconds"),
                 "estado_canales": estado,
                 # Texto que realmente salió (ya sincronizado si se corrigió el borrador).
                 "volanta": volanta, "titulo": titular, "resumen": resumen, "texto": texto})
    if yt_info:
        fila.update({
            "yt_video_id": yt_info.get("id", ""),
            "yt_url": yt_info.get("short_url") or yt_info.get("url", ""),
            "yt_watch_url": yt_info.get("watch_url", ""),
            "yt_titulo": titular,
            "yt_privacy": yt_info.get("privacy", ""),
            "fecha_youtube": datetime.now().isoformat(timespec="seconds"),
        })
    _guardar_ledger(rows)
    _a_distribuidor(fila, reel_url, titular, resumen or texto, post_url, yt_info, reel_local)

    borrar = ""
    webapp = get("APPROVE_WEBAPP_URL")
    if webapp and draft_id and estado["wix"] == "ok":
        tok = get("WEBAPP_TOKEN"); t = f"&token={quote(tok)}" if tok else ""
        borrar = (f"<div style='margin:14px 0'>"
                  f"{_boton(f'{webapp}?action=delete&post={quote(draft_id)}{t}', '🗑️ Borrar de la web', color='#b00020')}"
                  f"</div>")
    yt_url_aviso = yt_info.get("short_url") or yt_info.get("url", "")
    yt_ico = "✅" if estado["youtube"] == "ok" else ("➖" if estado["youtube"] == "omitido" else "❌")
    yt_extra = f" — <a href='{yt_url_aviso}'>{_hesc(yt_url_aviso)}</a>" if yt_url_aviso else ""
    html = (f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
            f"<h2 style='color:#e2620c'>Foto-nota publicada</h2>"
            f"<p style='font-size:18px'><b>{_hesc(titular)}</b></p>"
            f"<ul style='line-height:1.8;list-style:none;padding:0'>"
            f"<li>{'✅' if estado['instagram'] == 'ok' else '❌'} Instagram</li>"
            f"<li>{'✅' if estado['facebook'] == 'ok' else '❌'} Facebook</li>"
            f"{_historias_li(estado)}"
            f"<li>{yt_ico} YouTube Shorts{yt_extra}</li>"
            f"<li>{'✅' if estado['wix'] == 'ok' else '❌'} Web"
            + (f" — <a href='{post_url}'>{_hesc(post_url)}</a>" if post_url else "") + "</li>"
            f"</ul>{borrar}</div>")
    _enviar_aviso(f"Foto-nota publicada: {titular}",
                  f"Se publicó «{title}» (reel de la foto a FB/IG + YouTube + TikTok + "
                  f"nota web con el reel).\n{post_url}",
                  html=html)
    logger.info("=== Foto-nota (etapa 2): fin ===")


def run_placa_web(folder: str = "", dry_run: bool = False) -> None:
    """Publica SOLO la nota web de una foto-nota que YA salió a las redes.

    Para el caso en que Wix estaba caído justo cuando se aprobó: la nota salió a Instagram,
    Facebook y YouTube, y el resumen quedó con `web=omitido` (pasó el 2026-09-21). Desde
    entonces la etapa 2 rearma sola el borrador que falte, así que esto es el rescate de las
    que quedaron colgadas ANTES de ese arreglo —o de una caída de Wix tan larga que tampoco
    funcione el reintento—.

    NO toca ninguna red: no vuelve a postear en Instagram, ni en Facebook, ni en YouTube.
    Arma el borrador con el texto que quedó guardado y las fotos de la carpeta, le embebe el
    Short de YouTube si lo hubo, lo publica y deja el registro al día.

    Uso:  main.py --placa-web --file <nombre de la carpeta>
    """
    modo = "SIMULACIÓN (dry-run)" if dry_run else "PUBLICACIÓN REAL (solo web)"
    logger.info(f"=== Nota web atrasada [{modo}] — folder='{folder}' ===")
    rows = _leer_ledger()
    if folder:
        # Con nombre, manda el nombre. NUNCA se cae al automático: publicar la nota
        # EQUIVOCADA por un nombre mal tipeado sería mucho peor que no publicar ninguna.
        fila = _buscar_fila(rows, folder)
        if fila is None:
            logger.error(f"No encontré «{folder}» en el registro. Ojo: el registro vivo es "
                         f"el de la nube (`state/`), el de la PC está viejo.")
            return
    else:
        # Sin nombre: la última que haya quedado publicada en las redes pero no en la web.
        pendientes = [r for r in rows
                      if str(r.get("estado", "")).startswith("publicado")
                      and not r.get("post_url")
                      and (r.get("estado_canales") or {}).get("wix") != "ok"]
        if not pendientes:
            logger.error("No hay ninguna nota publicada en las redes a la que le falte la web.")
            return
        fila = pendientes[-1]
        logger.info(f"Sin --file: agarro la última que le falta la web → «{fila.get('file')}»")
    if fila.get("post_url") or (fila.get("estado_canales") or {}).get("wix") == "ok":
        logger.info(f"«{fila.get('titulo', '')}» ya tiene su nota web: {fila.get('post_url')}")
        return

    carpeta = _find_folder(fila["file"])
    fotos = [p for p in sorted(carpeta.iterdir())
             if p.is_file() and p.suffix.lower() in IMG_EXTS] if carpeta else []
    if not fotos:
        logger.error(f"No encontré las fotos de '{fila['file']}': sin ellas no puedo armar "
                     f"la nota web.")
        return

    volanta = fila.get("volanta", ""); titular = fila.get("titulo", "")
    texto = fila.get("texto", ""); resumen = fila.get("resumen", "")
    title = f"{volanta} — {titular}" if volanta else titular
    yt_url = fila.get("yt_url", "")
    if dry_run:
        logger.info(f"[dry-run] publicaría SOLO la web de «{title}» con {len(fotos)} foto(s)"
                    + (f" + el Short {yt_url}" if yt_url else "") + ". Sin tocar las redes.")
        return

    try:
        info = _retry(lambda: wix.crear_borrador_galeria(
            title, titular + ("\n\n" + texto if texto else ""), fotos,
            video_urls=[], page=0, description=resumen),
            etiqueta="[wix] crear el borrador atrasado")
        draft_id = info["draft_id"]
    except Exception as e:                                       # noqa: BLE001
        logger.error(f"[wix] no pude crear el borrador: {e}")
        return
    if yt_url:
        try:
            _retry(lambda: wix.insertar_video_youtube(draft_id, yt_url),
                   etiqueta="[wix] embeber YouTube")
        except Exception as e:                                   # noqa: BLE001
            logger.error(f"[wix] no se pudo embeber el YouTube (la nota igual sale): {e}")
    try:
        res = _retry(lambda: wix.publicar_borrador(draft_id), etiqueta="[wix] publicar")
        post_url = (res or {}).get("url", "")
    except Exception as e:                                       # noqa: BLE001
        logger.error(f"[wix] no pude publicar el borrador {draft_id}: {e}")
        return

    rows = _leer_ledger()
    f2 = _buscar_fila(rows, fila["file"]) or fila
    canales = dict(f2.get("estado_canales") or {})
    canales["wix"] = "ok"
    f2.update({"draft_id": draft_id, "post_url": post_url, "estado_canales": canales})
    _guardar_ledger(rows)
    logger.info(f"[wix] nota web publicada (atrasada): {post_url}")
    _enviar_aviso(f"Nota web publicada (la que había quedado sin web): {titular}",
                  f"«{titular}» ya estaba en las redes pero le faltaba la web porque Wix "
                  f"estaba caído al aprobarla. Ya está publicada:\n{post_url}\n\n"
                  f"No se volvió a postear en ninguna red.")
    logger.info("=== Nota web atrasada: fin ===")


# ── Historias (pedido del usuario 2026-09-26) ────────────────────────────────────────────
# Cada reel del bot sale TAMBIÉN como historia en Instagram y Facebook. Meta no acepta historias
# de más de 60 segundos (verificado en su documentación: IG 3–60 s, FB hasta 60 publicada) y el
# usuario eligió que esas NO suban, en vez de armar una versión corta. Por la API tampoco se
# pueden poner stickers de link ni texto: la historia es el video del reel tal cual.
# `REEL_HISTORIAS=0` lo apaga.
HISTORIA_MAX_SEG = 60.0
HISTORIA_MIN_SEG = 3.0


def _historias_on() -> bool:
    return (get("REEL_HISTORIAS") or "1").strip().lower() not in ("0", "no", "false", "off")


def _copia_historia_fb(local_reel: Path) -> Path:
    """Facebook pide el audio de las historias a 48 kHz y el reel sale a 44,1. Se rehace SOLO el
    audio (el video se copia, así que tarda un segundo). Si no hay audio o algo falla, va el
    reel tal cual: con los reels mudos de «las 5 más leídas» la historia de FB ya andaba."""
    try:
        import subprocess
        from video import _ffmpeg, has_audio
        if not has_audio(local_reel):
            return local_reel
        salida = local_reel.with_name(local_reel.stem + "_historia.mp4")
        subprocess.run([_ffmpeg(), "-y", "-i", str(local_reel), "-c:v", "copy", "-c:a", "aac",
                        "-ar", "48000", "-ac", "2", "-b:a", "128k", "-movflags", "+faststart",
                        str(salida)], capture_output=True, check=True, timeout=300)
        return salida
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[facebook] no pude pasar el audio de la historia a 48 kHz ({e}); "
                       f"va el reel tal cual.")
        return local_reel


def _publicar_historias(reel_url: str, local_reel, plats, estado: dict, fila: dict) -> None:
    """Sube el reel como HISTORIA a Instagram y a Facebook. Nunca voltea la publicación: cada
    red es independiente y lo que falla queda anotado.

    Deja el resultado en `estado["ig_historia"]` / `estado["fb_historia"]` (salen en el mail) y
    el id en la `fila` (`ig_historia_id` / `fb_historia_id`): si la publicación se reintenta, la
    historia que ya salió no se duplica."""
    if not _historias_on() or not local_reel:
        return
    redes = [r for r in ("instagram", "facebook") if r in plats]
    if not redes:
        return
    try:
        from video import duration_seconds
        dur = float(duration_seconds(local_reel) or 0)
    except Exception:  # noqa: BLE001
        dur = 0.0
    if not (HISTORIA_MIN_SEG <= dur <= HISTORIA_MAX_SEG):
        motivo = (f"omitida (dura {dur:.0f} s; las historias admiten hasta "
                  f"{HISTORIA_MAX_SEG:.0f})" if dur else "omitida (no pude medir el video)")
        for red in redes:
            estado["ig_historia" if red == "instagram" else "fb_historia"] = motivo
        logger.info(f"[historias] {motivo}.")
        return
    # Las historias son 9:16. Un reel 4:5 (lo apaisado de los corresponsales, 2026-10-03) va con
    # bandas grafito arriba y abajo; Instagram la pide por URL, así que esa copia se sube aparte.
    try:
        from video import _dimensiones, a_9x16
        w, h = _dimensiones(local_reel)
        if w and h and h / w < 1.7:
            local_reel = a_9x16(Path(local_reel),
                                Path(local_reel).with_name(Path(local_reel).stem + "_9x16.mp4"))
            if "instagram" in redes and not fila.get("ig_historia_id"):
                reel_url = upload_reel(local_reel)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[historias] no pude llevar el reel a 9:16 ({e}); va como está.")
    if "instagram" in redes and reel_url:
        if fila.get("ig_historia_id"):
            estado["ig_historia"] = "ok"
        else:
            try:
                res = instagram.publish_video_story(reel_url)
                fila["ig_historia_id"] = (res or {}).get("id", "")
                estado["ig_historia"] = "ok"
                logger.info(f"[instagram] historia OK (id={fila['ig_historia_id']})")
            except Exception as e:  # noqa: BLE001
                estado["ig_historia"] = f"falló: {e}"
                logger.error(f"[instagram] historia FALLÓ: {e}")
    if "facebook" in redes:
        if fila.get("fb_historia_id"):
            estado["fb_historia"] = "ok"
        else:
            try:
                res = facebook.publish_video_story(_copia_historia_fb(Path(local_reel)))
                fila["fb_historia_id"] = (res or {}).get("id", "")
                estado["fb_historia"] = "ok"
                logger.info(f"[facebook] historia OK (id={fila['fb_historia_id']})")
            except Exception as e:  # noqa: BLE001
                estado["fb_historia"] = f"falló: {e}"
                logger.error(f"[facebook] historia FALLÓ: {e}")


def _historias_li(estado: dict) -> str:
    """Los renglones de las historias para los mails de estado (vacío si no se intentaron)."""
    out = ""
    for clave, nombre in (("ig_historia", "Historia de Instagram"),
                          ("fb_historia", "Historia de Facebook")):
        st = estado.get(clave)
        if not st:
            continue
        ico = "✅" if st == "ok" else ("➖" if str(st).startswith("omitid") else "❌")
        out += f"<li>{ico} <b>{nombre}:</b> {_hesc('publicada' if st == 'ok' else st)}</li>"
    return out


def _historias_txt(estado: dict) -> str:
    partes = [f"{n}={estado[c]}" for c, n in (("ig_historia", "Historia IG"),
                                              ("fb_historia", "Historia FB")) if estado.get(c)]
    return (", " + ", ".join(partes)) if partes else ""


def _links_publicados(estado: dict, post_url: str, ig_id: str, fb_id: str, yt_info: dict) -> dict:
    """{web, instagram, facebook, youtube}: el link de cada red donde salió ok. Nunca rompe: el link que no
    se pueda sacar, falta."""
    links = {}
    try:
        if estado.get("wix") == "ok" and post_url:
            links["web"] = post_url
        if estado.get("instagram") == "ok" and ig_id:
            links["instagram"] = instagram.permalink(ig_id)
        if estado.get("facebook") == "ok" and fb_id:
            links["facebook"] = facebook.permalink(fb_id)
        if estado.get("youtube") == "ok":
            links["youtube"] = ((yt_info or {}).get("short_url") or (yt_info or {}).get("watch_url")
                                or (yt_info or {}).get("url", ""))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"no pude armar todos los links de la publicación: {e}")
    return {k: v for k, v in links.items() if v}


def _avisar_estado(fila: dict, estado: dict, post_url: str, yt_info: dict, links: dict | None = None) -> None:
    """Manda un mail con el ESTADO de publicación por canal (IG/FB/YouTube/Wix)."""
    titulo = fila.get("titulo") or fila.get("file", "")
    iconos = {"ok": "✅", "omitido": "➖"}

    def _li(nombre: str, clave: str, extra: str = "") -> str:
        st = estado.get(clave, "omitido")
        ico = iconos.get(st, "❌")
        txt = "publicado" if st == "ok" else st
        return f"<li>{ico} <b>{nombre}:</b> {_hesc(txt)}{extra}</li>"

    yt_extra = ""
    if yt_info.get("short_url"):
        priv = yt_info.get("privacy", "")
        nota_priv = " <i>(privado — falta auditoría de la API)</i>" if priv and priv != "public" else ""
        yt_extra = f' — <a href="{yt_info["short_url"]}">{_hesc(yt_info["short_url"])}</a>{nota_priv}'
    wix_extra = f' — <a href="{post_url}">{_hesc(post_url)}</a>' if post_url else ""

    # Botón «Borrar de la web»: borra SOLO la nota de Wix (no FB/IG/YouTube).
    borrar = ""
    webapp = get("APPROVE_WEBAPP_URL")
    pid = fila.get("draft_id")
    if webapp and pid and estado.get("wix") == "ok":
        tok = get("WEBAPP_TOKEN")
        t = f"&token={quote(tok)}" if tok else ""
        borrar = (f"<div style='margin:14px 0'>"
                  f"{_boton(f'{webapp}?action=delete&post={quote(pid)}{t}', '🗑️ Borrar de la web', color='#b00020')}"
                  f"</div><p style='color:#999;font-size:12px'>Solo borra la nota de la web; "
                  f"el reel de FB/IG y el Short de YouTube se borran a mano.</p>")

    html = (
        f"<div style='font-family:Arial;max-width:600px;color:#222;font-size:16px'>"
        f"<h2 style='color:#e2620c'>Estado de publicación</h2>"
        + ("<p style='color:#888;font-size:13px'>Publicada <b>directo, sin revisión</b>: el "
           "número que la mandó está habilitado.</p>" if fila.get("publicacion_directa") else "")
        + f"<p style='font-size:18px'><b>{_hesc(titulo)}</b></p>"
        f"<ul style='line-height:1.8;list-style:none;padding:0'>"
        f"{_li('Instagram', 'instagram')}"
        f"{_li('Facebook', 'facebook')}"
        f"{_historias_li(estado)}"
        f"{_li('YouTube Shorts', 'youtube', yt_extra)}"
        f"{_li('Web (Wix)', 'wix', wix_extra)}"
        f"</ul>{borrar}</div>"
    )
    cuerpo = (f"Estado de publicación de «{titulo}»:\n"
              f"- Instagram: {estado.get('instagram')}\n"
              f"- Facebook: {estado.get('facebook')}\n"
              f"- YouTube: {estado.get('youtube')}"
              + (f" ({yt_info.get('short_url')})" if yt_info.get('short_url') else "") + "\n"
              f"- Web (Wix): {estado.get('wix')}" + (f" ({post_url})" if post_url else "") + "\n")
    _enviar_aviso(("Publicado directo: " if fila.get("publicacion_directa")
                   else "Estado de publicación: ") + titulo, cuerpo, html=html)
    from utils import editor_wa
    editor_wa.confirmar_publicado(fila.get("file", ""), links if links is not None else post_url)
